import datetime
import threading
from pathlib import Path

import appdirs
import jwt
from flask import Blueprint, Response, jsonify, request
from flask_restx import Resource

from simdb.database import Database
from simdb.remote.core.auth import AuthenticationError, User, requires_auth
from simdb.remote.core.typing import current_app
from simdb.validation.validator import Validator

from .v1 import api as api_v1
from .v1 import namespaces as namespaces_v1
from .v1_1 import api as api_v1_1
from .v1_1 import namespaces as namespaces_v1_1
from .v1_2 import api as api_v1_2
from .v1_2 import namespaces as namespaces_v1_2
from .v1_3 import api as api_v1_3
from .v1_3 import namespaces as namespaces_v1_3


def error(message: str) -> Response:
    response = jsonify(error=message)
    response.status_code = 500
    return response


blueprints = {}


def register(api, version, namespaces):
    version_str = version.replace(".", "_")
    blueprint = Blueprint(f"api_{version_str}", f"{__name__}.{version_str}")
    blueprints[version] = blueprint

    def index():
        return jsonify(
            {
                "api": "simdb",
                "api_version": api.version,
                "endpoints": [
                    request.url + "simulations",
                    request.url + "files",
                    request.url + "validation_schema",
                    request.url + "metadata",
                    request.url + "upload_options",
                ],
                "documentation": request.url + "docs",
            }
        )

    api.render_root = index

    api.init_app(blueprint)

    for namespace in namespaces:
        api.add_namespace(namespace)

    @blueprint.record
    def setup_db(setup_state):
        config = setup_state.app.simdb_config
        db_type = config.get_option("database.type")

        if db_type == "postgres":
            args = config.get_section("database")
            setup_state.app.db = Database(
                Database.DBMS.POSTGRESQL,
                scopefunc=lambda: threading.get_ident(),
                **args,
            )
        elif db_type == "sqlite":
            db_dir = appdirs.user_data_dir("simdb")
            file = Path(config.get_option("database.file", default=None)) or Path(
                db_dir, "remote.db"
            )
            file.parent.mkdir(parents=True, exist_ok=True)
            setup_state.app.db = Database(
                Database.DBMS.SQLITE, scopefunc=lambda: threading.get_ident(), file=file
            )
        else:
            raise RuntimeError(f"Unknown database type in configuration: {db_type}.")

    @blueprint.teardown_request
    def remove_db_session(_error):
        if current_app.db:
            current_app.db.remove()

    @api.errorhandler(AuthenticationError)
    def handle_authentication_error(err: Exception):
        notes = getattr(err, "__notes__", None)
        note_text = ""
        if notes:
            note_text = " | notes=" + "; ".join(notes)
        header_names = sorted(request.headers.keys())
        current_app.logger.debug(
            "AuthenticationError on %s %s from %s headers=%s: %s%s",
            request.method,
            request.path,
            request.remote_addr,
            header_names,
            err,
            note_text,
        )
        return {"message": str(err)}, 401

    @api.route("/")
    class Index(Resource):
        @api.doc(security=[])
        def get(self):
            return index()

    @api.route("/token")
    class Token(Resource):
        @api.doc(security="basicAuth")
        @api.response(200, "Success")
        @api.response(401, "Unauthorized")
        @requires_auth()
        def get(self, user: User):
            """Issue an authentication token.

            Exchanges HTTP basic-auth credentials for a signed JWT that can be
            used to authenticate subsequent requests. The token expires after
            the server-configured lifetime.
            """
            auth = request.authorization
            if auth is None:
                return error("Authorization invalid")
            lifetime = current_app.simdb_config.get_option(
                "server.token_lifetime", default=30
            )
            if not isinstance(lifetime, int):
                return error("Token lifetime is not valid")
            payload = {
                "exp": datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(days=lifetime),
                "iat": datetime.datetime.now(datetime.timezone.utc),
                "sub": auth.username,
                "email": user.email,
            }
            ret = {
                "status": "success",
                "token": jwt.encode(
                    payload, current_app.config.get("SECRET_KEY", ""), algorithm="HS256"
                ),
            }
            return jsonify(ret)

    @api.route("/validation_schema")
    class ValidationSchema(Resource):
        @requires_auth()
        def get(self, user: User):
            """Return the configured validation schemas.

            Returns the metadata validation schemas the server applies to
            simulations, as configured on the server.
            """
            config = current_app.simdb_config
            return jsonify(Validator.validation_schemas(config, None))

    @api.route("/upload_options")
    class UploadOptions(Resource):
        @requires_auth()
        def get(self, user: User):
            """Return the server's upload options.

            Returns the server-side upload behaviour flags clients should honour
            when pushing simulations, such as whether files and IMAS data are
            copied onto the server, whether the server automatically
            validates simulations on push, and whether it keeps array values.
            """
            config = current_app.simdb_config
            options = {
                "copy_files": config.get_option("server.copy_files", default=True),
                "copy_ids": config.get_option("server.copy_ids", default=True),
                "auto_validate": config.get_option(
                    "validation.auto_validate", default=False
                ),
                "keep_values": config.get_option("server.keep_values", default=False),
            }

            return jsonify(options)


register(api_v1, "v1", namespaces_v1)
register(api_v1_1, "v1.1", namespaces_v1_1)
register(api_v1_2, "v1.2", namespaces_v1_2)
register(api_v1_3, "v1.3", namespaces_v1_3)
