import logging
import os
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Iterable, List
from uuid import UUID

from celery.signals import worker_ready

from simdb.checksum import format_checksum, has_algorithm_prefix, hash_file
from simdb.config import Config
from simdb.database.database import get_db
from simdb.database.models import File
from simdb.database.online_migrations import run_online_migrations
from simdb.email.server import EmailServer
from simdb.enums import IngestionStatus
from simdb.imas.utils import (
    SimDBUrl,
    convert_uri,
    imas_backend_for_directory,
    remote_substitution_enabled,
)
from simdb.remote.core.cache_backend import clear_api_cache_from_worker
from simdb.remote.models import FileData, FileDataList
from simdb.validation import ValidationReport, record_validation, validate_simulation
from simdb.workers.celery import celery_app

logger = logging.getLogger(__name__)


class IngestionError(ValueError):
    """A problem with the uploaded simulation that the client can act on.

    Its message is stored with the simulation and returned to the client by
    the status endpoint, so it must describe the upload and not the server.
    Any other exception during the ingestion is reported to the client by
    type only, with the details kept in the worker log.
    """


@celery_app.task
def send_email_task(
    subject: str,
    body: str,
    to_addresses: List[str],
) -> dict:
    config = Config()
    config.load()

    email_server = EmailServer(config)
    email_server.send_message(subject, body, to_addresses)

    return {
        "status": "sent",
        "subject": subject,
        "recipients": to_addresses,
    }


_EMAIL_FOOTER = (
    "\n\nNote: please don't reply to this email, replies to this address are "
    "not monitored."
)


def _simulation_label(simulation) -> str:
    return simulation.alias or simulation.uuid.hex


def _notify_watchers(simulation, subject: str, message: str) -> None:
    """Queue an email to a simulation's watchers, if it has any."""
    to_addresses = [watcher.email for watcher in simulation.watchers]
    if to_addresses:
        send_email_task.delay(subject, message, to_addresses)


def _imas_path_to_uri(imas_path: Path) -> SimDBUrl:
    if imas_path.suffix == ".nc":
        return SimDBUrl.build(scheme="file", path=imas_path.as_posix())

    try:
        backend = imas_backend_for_directory(imas_path)
    except ValueError as err:
        # The uploaded output directory holds no recognisable IMAS data: that
        # is about the upload, so the client may see the message.
        raise IngestionError(str(err)) from err

    return SimDBUrl.build(
        scheme="imas", path=backend, query=f"path={imas_path.as_posix()}"
    )


def _resolve_uri_to_path(uri: SimDBUrl, config: Config) -> Path:
    partition = uri.scheme
    if not partition:
        raise IngestionError("Partition not given")
    partition_path_str = config.get_string_option(
        f"partition.{partition}", default=None
    )
    if not partition_path_str:
        raise IngestionError(f"Partition '{partition}' not found in config")
    partition_path = Path(partition_path_str)
    path = uri.path
    if not path:
        raise IngestionError("Path not given")
    path = Path(path)
    path = path.relative_to(path.anchor)
    # Standard schemes (e.g. ``http``) parse the first path segment as the URL
    # authority. Fold it back in so the full relative path is reconstructed.
    if uri.host:
        path = Path(uri.host) / path
    target = (partition_path / path).resolve()
    if not target.is_relative_to(partition_path):
        raise IngestionError("Access denied.")
    return target


def _resolve_paths(files_data: list[FileData], config: Config) -> list[Path]:
    return [_resolve_uri_to_path(SimDBUrl(f.uri), config) for f in files_data]


def _resolve_destination_path(
    source: Path, common_root: Path, dst_basepath: Path
) -> Path:
    return dst_basepath / source.relative_to(common_root)


def _copy_files(
    paths: Iterable[Path],
    common_root: Path,
    dst_basepath: Path,
):
    for source in paths:
        destination = _resolve_destination_path(source, common_root, dst_basepath)
        destination.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(source, destination)


def _checksum_matches(path: Path, expected: str) -> bool:
    """Whether ``path`` matches ``expected``."""
    return format_checksum(hash_file(path)) == expected


def _verify_checksum(path: Path, expected: str) -> None:
    """Raise ``ValueError`` unless ``expected`` is a prefixed checksum of ``path``."""
    if not has_algorithm_prefix(expected):
        raise ValueError("Checksum must include an algorithm prefix (e.g. 'sha1:...')")
    if not _checksum_matches(path, expected):
        raise ValueError("Hash of file does not match provided checksum")


def _get_imas_identifier_path(path: Path) -> Path:
    if path.suffix == ".nc":
        return path
    return path.parent


def _create_file_from_data(
    data: FileData, config: Config, imas_identifier_path: Path
) -> File:
    uri = SimDBUrl(data.uri)
    path = _resolve_uri_to_path(uri, config)

    _verify_checksum(path, data.checksum)

    file = File.from_data_model(data)
    file.uri = _imas_path_to_uri(imas_identifier_path)
    if file.uri.scheme == "imas" and remote_substitution_enabled(config):
        file.uri = convert_uri(file.uri, imas_identifier_path, config)

    return file


def _create_files_from_data_list(
    files_data: list[FileData], config: Config, common_root: Path, dst_basepath: Path
) -> list[File]:
    seen_imas_paths: set[Path] = set()
    files: list[File] = []

    for file_data in files_data:
        uri = SimDBUrl(file_data.uri)
        path = _resolve_destination_path(
            _resolve_uri_to_path(uri, config), common_root, dst_basepath
        )

        if file_data.type == "IMAS":
            imas_path = _get_imas_identifier_path(path)
            if imas_path in seen_imas_paths:
                continue
            seen_imas_paths.add(imas_path)
            file = _create_file_from_data(file_data, config, imas_path)
        else:
            _verify_checksum(path, file_data.checksum)
            file = File.from_data_model(file_data)
            file.uri = SimDBUrl.build(scheme="file", path=path.as_posix())

        files.append(file)

    return files


@celery_app.task
def copy_files_task(
    simulation_uuid: UUID,
    input_files_d: list[FileData],
    output_files_d: list[FileData],
):
    input_files = FileDataList.model_validate(input_files_d).root
    output_files = FileDataList.model_validate(output_files_d).root
    config = Config()
    config.load()
    database = get_db(config)

    simulation = database.get_simulation(simulation_uuid.hex)
    simulation.ingestion_status = IngestionStatus.COPYING
    database.session.commit()

    try:
        input_paths = _resolve_paths(input_files, config)
        output_paths = _resolve_paths(output_files, config)
        paths = set(input_paths + output_paths)
        if len(paths) == 0:
            common_root = Path()
        elif len(paths) == 1:
            common_root = next(iter(paths)).parent
        else:
            common_root = Path(os.path.commonpath(paths))
        dst_basepath: Path = (
            Path(config.get_string_option("server.upload_folder")) / simulation_uuid.hex
        )

        _copy_files(paths, common_root, dst_basepath)

        inputs = _create_files_from_data_list(
            input_files, config, common_root, dst_basepath
        )
        outputs = _create_files_from_data_list(
            output_files, config, common_root, dst_basepath
        )

        for f in [*inputs, *outputs]:
            database.session.add(f)

        simulation.inputs = inputs
        simulation.outputs = outputs
        simulation.ingestion_status = IngestionStatus.COPIED
        database.session.commit()
        clear_api_cache_from_worker(config)
    except Exception as err:
        if isinstance(err, IngestionError):
            reason = str(err)
        else:
            # Paths, configuration and database errors are the operator's
            # business: keep them out of the reason the client sees.
            logger.exception(
                "Copying the files of simulation %s failed", simulation_uuid.hex
            )
            reason = (
                f"{type(err).__name__} while copying the files; "
                "see the worker log for details"
            )
        simulation.fail_ingestion(reason)
        database.session.commit()
        clear_api_cache_from_worker(config)
        label = _simulation_label(simulation)
        _notify_watchers(
            simulation,
            f"Simulation {label} ingestion failed",
            f"Ingestion of simulation {label} failed while copying files. "
            f"Please check the uploaded files and try again.{_EMAIL_FOOTER}",
        )
        raise
    finally:
        database.close()


@celery_app.task
def validate_simulation_task(simulation_uuid: UUID):
    """Validate the metadata and files of an ingested simulation.

    Runs the same checks as a v1.2 upload with ``validation.auto_validate``:
    the metadata schemas and, when ``file_validation.type`` is configured, the
    file validator (the IMAS-Validator for ``ids_validator``). The outcome is
    recorded as for v1.2: the simulation status becomes passed or failed and
    the report of every check is stored in the simulation metadata. Watchers
    are told about a failure.

    Validation is decoupled from the ingestion: it runs after the simulation
    has been marked COMPLETED and never changes the ingestion status, so a
    client does not wait for it.
    """
    config = Config()
    config.load()
    database = get_db(config)

    try:
        simulation = database.get_simulation(simulation_uuid.hex)
        try:
            report = validate_simulation(simulation, config)
        except Exception as err:
            # A validator that cannot run (not installed, misconfigured, a bad
            # schema) is a failed validation too: record why, so the outcome
            # is visible on the simulation and not only in this worker's log.
            logger.exception(
                "Validation of simulation %s could not run", simulation_uuid.hex
            )
            report = ValidationReport(error=f"{type(err).__name__}: {err}")
        record_validation(simulation, report)
        database.session.commit()
        # The API may have cached the simulation before the outcome was known.
        clear_api_cache_from_worker(config)

        if report.error is not None:
            # The validator could not run: that is the operator's problem,
            # already logged above, not something the watchers can act on.
            return
        if not report.passed:
            logger.warning(
                "Validation of simulation %s failed:\n%s",
                simulation_uuid.hex,
                report.text,
            )
            label = _simulation_label(simulation)
            _notify_watchers(
                simulation,
                f"Simulation {label} failed validation",
                f"Validation of simulation {label} failed:\n\n"
                f"{report.text}{_EMAIL_FOOTER}",
            )
    finally:
        database.close()


@celery_app.task
def complete_ingestion_task(simulation_uuid: UUID):
    config = Config()
    config.load()
    database = get_db(config)

    try:
        simulation = database.get_simulation(simulation_uuid.hex)
        simulation.ingestion_status = IngestionStatus.COMPLETED
        database.session.commit()
        clear_api_cache_from_worker(config)

        label = _simulation_label(simulation)
        _notify_watchers(
            simulation,
            f"Simulation {label} ingested",
            f"Simulation {label} has been successfully ingested into "
            f"SimDB.{_EMAIL_FOOTER}",
        )
    finally:
        database.close()


@celery_app.task
def fail_stale_ingestions_task() -> dict:
    """Periodic sweep that fails simulations stuck in a non-terminal ingestion
    state.
    """
    config = Config()
    config.load()
    database = get_db(config)

    try:
        timeout = config.get_int_option("celery.stale_ingestion_timeout", default=7200)
        failed = database.fail_stale_ingestions(timedelta(seconds=timeout))
        if failed:
            logger.warning("Marked %d stale ingestion(s) as failed", failed)
            clear_api_cache_from_worker(config)
        return {"failed": failed}
    finally:
        database.close()


@celery_app.task
def cleanup_http_staging_task(simulation_uuid: UUID):
    """Remove a simulation's staged files from the ``http`` partition.

    HTTP-uploaded files are staged into the ``http`` partition and then copied
    into the simulation's upload folder by :func:`copy_files_task`. Once copied
    they are duplicates, so the staging directory is removed here.
    """
    config = Config()
    config.load()

    partition_path_str = config.get_string_option("partition.http", default=None)
    if not partition_path_str:
        return

    partition_path = Path(partition_path_str).resolve()
    staging_dir = (partition_path / simulation_uuid.hex).resolve()
    # Guard against escaping the partition before removing anything.
    if staging_dir.is_relative_to(partition_path) and staging_dir != partition_path:
        shutil.rmtree(staging_dir, ignore_errors=True)


@celery_app.task
def run_online_migrations_task() -> dict:
    """Run all pending online (data) migrations against the server database.

    Automatically queued when a Celery worker becomes ready. Every migration is
    idempotent, so running this repeatedly (e.g. once per worker) is safe.
    """
    config = Config()
    config.load()
    database = get_db(config)

    try:
        results = run_online_migrations(database, config)
        return {"status": "completed", "migrations": results}
    finally:
        database.close()


@worker_ready.connect
def _queue_online_migrations(sender=None, **_kwargs) -> None:
    """Queue the online migrations once a worker is ready to process them."""
    run_online_migrations_task.delay()
