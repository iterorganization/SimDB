import re
import shutil
import sys
import uuid
from collections.abc import Iterable
from pprint import pprint
from typing import TYPE_CHECKING, List, Optional, Tuple, Type, Union

import click
from rich.console import Console
from rich.progress import Progress
from semantic_version import Version

from simdb.cli.date_filter import filter_by_dates, split_date_constraints
from simdb.cli.remote_api import APIError, RemoteAPI
from simdb.database.models.simulation import Simulation
from simdb.database.models.watcher import Watcher
from simdb.notifications import Notification

from . import check_meta_args, pass_config, query_help
from .utils import (
    metadata_key_types,
    no_results_hints,
    print_simulations,
    print_trace,
)
from .validators import validate_non_negative, validate_positive

pass_api = click.make_pass_decorator(RemoteAPI)

if TYPE_CHECKING or "sphinx" in sys.modules:
    from click import Context

    from simdb.config import Config


class RemoteGroup(click.Group):
    def parse_args(self, ctx, args):
        cmds = []
        skip_next = False
        for a in args:
            if a.startswith("-"):
                # Group options (--username, --password) all take a value.
                skip_next = "=" not in a and a not in ctx.help_option_names
                continue
            if skip_next:
                skip_next = False
                continue
            cmds.append(a)
        help_options = [a for a in args if a in ctx.help_option_names]
        if help_options:
            # Skip the optional NAME so help is shown for the subcommand.
            if cmds and cmds[0] not in self.commands:
                cmds = cmds[1:]
            cmd = self
            for c in cmds:
                if not isinstance(cmd, click.Group):
                    break
                if c not in cmd.commands:
                    raise click.UsageError(f"No such command '{c}'.", ctx)
                cmd = cmd.commands[c]
            ctx.command = cmd
            args = [help_options[0]]
        elif cmds and cmds[0] in self.commands:
            args.insert(args.index(cmds[0]), "")
        super().parse_args(ctx, args)


class RemoteSubGroup(click.Group):
    def format_usage(self, ctx, formatter):
        pieces = self.collect_usage_pieces(ctx)
        formatter.write_usage(
            ctx.command_path.replace("remote", f"remote [NAME] {self.name}"),
            " ".join(pieces),
        )


class _RemoteCommand(click.Command):
    subgroup: str = ""

    def format_usage(self, ctx, formatter):
        pieces = self.collect_usage_pieces(ctx)
        if self.subgroup:
            formatter.write_usage(
                ctx.command_path.replace(
                    "remote", f"remote [NAME] {self.subgroup} {self.name}"
                ),
                " ".join(pieces),
            )
        else:
            formatter.write_usage(
                ctx.command_path.replace("remote", f"remote [NAME] {self.name}"),
                " ".join(pieces),
            )


def remote_command_cls(subgroup: str = "") -> Type:
    """
    Customise the RemoteCommand class to hold the name of the subgroup if provided.
    This is required to properly format the help string for subgroup commands.
    """
    sub_command_cls = type("SubCommandCls", (_RemoteCommand,), {"subgroup": subgroup})
    return sub_command_cls


def is_empty(value) -> bool:
    return any(value) if isinstance(value, Iterable) else bool(value)


@click.group(cls=RemoteGroup, invoke_without_command=True)
@click.pass_context
@pass_config
@click.option("--username", help="Username used to authenticate with the remote.")
@click.option("--password", help="Password used to authenticate with the remote.")
@click.argument("name", required=False)
def remote(
    config: "Config",
    ctx: "Context",
    username: Optional[str],
    password: Optional[str],
    name: str,
):
    """Interact with the remote SimDB service.

    If NAME is provided this determines which remote server to communicate with,
    otherwise the server in the config file with default=True is used.
    """
    if not ctx.invoked_subcommand and not any(is_empty(i) for i in ctx.params.values()):
        click.echo(ctx.get_help())
    elif ctx.invoked_subcommand == "config":
        pass
    elif ctx.invoked_subcommand:
        if ctx.invoked_subcommand == "token" and sys.argv[-1] == "new":
            ctx.obj = RemoteAPI(name, username, password, config, use_token=False)
        else:
            ctx.obj = RemoteAPI(name, username, password, config)
    else:
        click.echo(ctx.get_help())


@remote.command("test", cls=remote_command_cls())
@pass_api
def remote_test(api: RemoteAPI):
    """
    Test that the remote is valid.
    """
    remote_version = api.version
    print(f"Remote is valid (remote API version: {remote_version})")


@remote.command("directory", cls=remote_command_cls())
@pass_api
def remote_directory(api: RemoteAPI):
    """
    Print the storage directory of the remote.
    """
    if api.version < Version("1.2.0"):
        raise click.ClickException(
            "Command not available with this remote. Requires API version >= 1.2."
        )
    print(api.get_directory())


@remote.group("config", cls=RemoteSubGroup)
def remote_config():
    """
    Configure the available remotes.
    """
    pass


@remote_config.command("default", cls=remote_command_cls("config"))
@pass_config
def config_default(config: "Config"):
    """
    Print the default remote.
    """
    click.echo(config.default_remote)


@remote_config.command("list", cls=remote_command_cls("config"))
@pass_config
def config_list(config: "Config"):
    """
    List available remotes.
    """
    r = re.compile(r"remote\.(.*)\.url: (.*)")
    for option in config.list_options():
        m = r.match(option)
        if m:
            options = {
                "firewall": config.get_option(f"remote.{m[1]}.firewall", default=None),
                "username": config.get_option(f"remote.{m[1]}.username", default=None),
            }
            options_str = ", ".join(
                f"{k}: {v}" for k, v in options.items() if v is not None
            )
            click.echo(
                f"{m[1]}: {m[2]}"
                + (f" [{options_str}]" if options_str else "")
                + (" (default)" if m[1] == config.default_remote else "")
            )


@remote_config.command("new", cls=remote_command_cls("config"))
@pass_config
@click.argument("name", required=True)
@click.argument("url", required=True)
@click.option(
    "--firewall",
    help="Specify the remote is behind a login firewall and what type it is.",
    type=click.Choice(["F5"], case_sensitive=False),
)
@click.option("--username", help="Username to use for remote.", type=str)
@click.option(
    "--default",
    is_flag=True,
    help="Set the new remote as the default.",
)
def config_new(
    config: "Config",
    name: str,
    url: str,
    firewall: Optional[str],
    username: Optional[str],
    default: bool,
):
    """
    Add a new remote.
    """
    config.set_option(f"remote.{name}.url", url)
    if firewall is not None:
        config.set_option(f"remote.{name}.firewall", firewall)
    if username is not None:
        config.set_option(f"remote.{name}.username", username)
    if default:
        config.default_remote = name
    config.save()


@remote_config.command("delete", cls=remote_command_cls("config"))
@pass_config
@click.argument("name", required=True)
def config_delete(config: "Config", name: str):
    """
    Delete a remote.
    """
    config.delete_section(f"remote.{name}")
    config.save()


@remote_config.command("set-default", cls=remote_command_cls("config"))
@pass_config
@click.argument("name", required=True)
def config_set_default(config: "Config", name: str):
    """
    Set a remote as default.
    """
    config.default_remote = name
    config.save()


@remote_config.command("get-default", cls=remote_command_cls("config"))
@pass_config
def config_get_default(config: "Config"):
    """
    Get the name of the default remote.
    """
    click.echo(config.default_remote)


@remote_config.command("set-option", cls=remote_command_cls("config"))
@pass_config
@click.argument("name", required=True)
@click.argument("option", required=True)
@click.argument("value", required=True)
def config_set_option(config: "Config", name: str, option: str, value: str):
    """
    Set a configuration option for a given remote.
    """
    config.set_option(f"remote.{name}.{option}", value)
    config.save()


_NOTIFICATION_NAMES = {
    value: notification.name
    for notification, value in Watcher.NOTIFICATION_CHOICES.items()
}
"""Notification names by the single character the remote reports them as."""


@remote.group(cls=RemoteSubGroup)
def watcher():
    """Manage simulation watchers on REMOTE SimDB server."""
    pass


@watcher.command("list", cls=remote_command_cls("watcher"))
@pass_api
@click.argument("sim_id")
def list_watchers(api: RemoteAPI, sim_id: str):
    """List watchers for simulation with given SIM_ID (UUID or alias)."""
    watchers = api.list_watchers(sim_id)
    if watchers:
        click.echo(f"Watchers for simulation {sim_id}:")
        for watcher in watchers:
            notification = _NOTIFICATION_NAMES.get(
                watcher.notification, watcher.notification
            )
            click.echo(f"{watcher.username} <{watcher.email}> ({notification})")
    else:
        click.echo(f"no watchers found for simulation {sim_id}")


@watcher.command("remove", cls=remote_command_cls("watcher"))
@pass_api
@click.argument("sim_id")
@click.option(
    "-u",
    "--user",
    help="Name of the user to remove as a watcher. Defaults to the signed-in user.",
)
def remove_watcher(api: RemoteAPI, sim_id: str, user: Optional[str]):
    """Remove a user from list of watchers on a simulation with given SIM_ID (UUID or
    alias)."""
    api.remove_watcher(sim_id, user)
    click.echo(f"Watcher successfully removed for simulation {sim_id}")


@watcher.command("add", cls=remote_command_cls("watcher"))
@pass_api
@click.argument("sim_id")
@click.option(
    "-u",
    "--user",
    help="Name of the user to add as a watcher. Defaults to the signed-in user.",
)
@click.option(
    "-e",
    "--email",
    help="Email of the user to add as a watcher. Defaults to the signed-in user's.",
)
@click.option(
    "-n",
    "--notification",
    type=click.Choice([i.name for i in Notification], case_sensitive=False),
    default=Notification.ALL.name,
    show_default=True,
)
def add_watcher(
    api: RemoteAPI,
    sim_id: str,
    user: Optional[str],
    email: Optional[str],
    notification: str,
):
    "Register a user as a watcher for a simulation with given SIM_ID (UUID or alias)."
    api.add_watcher(sim_id, user, email, getattr(Notification, notification))
    click.echo(f"Watcher successfully added for simulation {sim_id}")


@remote.command("schema", cls=remote_command_cls())
@pass_api
@click.option(
    "-d",
    "--depth",
    help="Limit the depth of elements of the schema printed to the console.",
    default=2,
    show_default=True,
    callback=validate_positive,
)
def remote_show_validation_schema(api: RemoteAPI, depth: int):
    """Show validation schemas for the given remote."""
    schemas = api.get_validation_schemas()
    for schema in schemas:
        pprint(schema, indent=2, depth=depth, width=shutil.get_terminal_size().columns)


@remote.command("list", cls=remote_command_cls())
@pass_api
@pass_config
@click.option(
    "-m",
    "--meta-data",
    "meta",
    help="Additional meta-data field to print.",
    multiple=True,
    default=[],
    metavar="NAME",
)
@click.option(
    "-l",
    "--limit",
    help="Limit number of returned entries (use 0 for no limit).",
    default=100,
    show_default=True,
    callback=validate_non_negative,
)
@click.option(
    "--uuid",
    "show_uuid",
    is_flag=True,
    help="Include UUID in the output.",
    default=False,
)
def remote_list(
    config: "Config", api: RemoteAPI, meta: List[str], limit: int, show_uuid: bool
):
    """List simulations available on remote."""
    check_meta_args(meta)
    simulations = api.list_simulations(meta, limit)
    print_simulations(
        simulations, verbose=config.verbose, metadata_names=meta, show_uuid=show_uuid
    )


@remote.command("version", cls=remote_command_cls())
@pass_api
def remote_version(api: RemoteAPI):
    """Show the SimDB version of the remote."""
    click.echo(f"Remote '{api.remote}' SimDB version: {api.server_version}")


@remote.command("info", cls=remote_command_cls())
@pass_api
@click.argument("sim_id")
def remote_info(api: RemoteAPI, sim_id: str):
    "Print information about simulation with given SIM_ID (UUID or alias) from remote."
    simulation = api.get_simulation(sim_id)
    click.echo(str(simulation))


@remote.command("trace", cls=remote_command_cls())
@pass_api
@click.argument("sim_id")
def remote_trace(api: RemoteAPI, sim_id: str):
    """Print provenance trace of simulation with given SIM_ID (UUID or alias) from
    remote.

    This shows a history of simulations that this simulation has replaced or been
    replaced by and what those simulations replaced or where replaced by and so on.

    If the outputs of this simulation are used as inputs of other simulations or if the
    inputs are generated by other simulations then these dependencies are also reported.
    """
    trace_data = api.trace_simulation(sim_id)
    print_trace(trace_data)


@remote.command("scicat-export", cls=remote_command_cls())
@pass_api
@click.option(
    "--scicat-url",
    required=True,
    help="URL of the SciCat API, e.g. https://scicat.example.org/api/v3.",
)
@click.option(
    "--scicat-token",
    envvar="SCICAT_TOKEN",
    required=True,
    help="SciCat API token (or set SCICAT_TOKEN).",
)
@click.option("--owner-group", required=True, help="SciCat ownerGroup for datasets.")
@click.option("--contact-email", required=True, help="SciCat contactEmail.")
@click.option(
    "--owner", help="SciCat owner. Defaults to each simulation's uploaded_by."
)
@click.option(
    "--access-group",
    "access_groups",
    multiple=True,
    help="SciCat accessGroups entry (repeatable).",
)
@click.option("--source-folder-host", help="SciCat sourceFolderHost, e.g. sdcc.")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Map and validate every simulation, but upload nothing.",
)
def remote_scicat_export(
    api: RemoteAPI,
    scicat_url: str,
    scicat_token: str,
    owner_group: str,
    contact_email: str,
    owner: Optional[str],
    access_groups: Tuple[str, ...],
    source_folder_host: Optional[str],
    dry_run: bool,
):
    """Export simulation metadata from the remote to SciCat.

    Each simulation becomes a SciCat derived dataset holding its metadata, storage
    path and parent links. No files are copied. Simulations exported earlier are
    skipped, so it is safe to run again.

    Needs the optional dependency: pip install 'imas-simdb[scicat]'.
    """
    # Deferred: importing Scitacean adds ~0.5 s, which every other simdb command
    # would pay if this were a top-level import.
    from simdb.export import scicat  # noqa: PLC0415

    if not scicat.scitacean_available:
        raise click.ClickException(scicat.INSTALL_HINT)

    client = scicat.connect(scicat_url, scicat_token)
    options = scicat.ExportOptions(
        owner_group=owner_group,
        contact_email=contact_email,
        simdb_url=api.url,
        owner=owner,
        access_groups=access_groups,
        source_folder_host=source_folder_host,
    )
    with Progress(console=Console(stderr=True), transient=True) as bar:
        task = bar.add_task("Checking SciCat", total=None)

        def on_progress(phase: str, done: int, total: int) -> None:
            bar.update(task, description=phase, completed=done, total=total)

        report = scicat.export_simulations(
            scicat.RemoteSource(api),
            client,
            options,
            dry_run=dry_run,
            on_progress=on_progress,
        )

    verb = "Would export" if dry_run else "Exported"
    click.echo(
        f"{verb} {len(report.exported)} simulation(s), "
        f"skipped {len(report.skipped)} already in SciCat and "
        f"{len(report.not_ingested)} not fully ingested, "
        f"{len(report.failed)} failed."
    )
    for sim_id, error in report.failed.items():
        click.echo(f"  {sim_id}: {error}", err=True)
    if report.failed:
        sys.exit(1)


@remote.command("query", cls=remote_command_cls(), help=query_help("remote", "remote"))
@pass_api
@pass_config
@click.argument("constraints", nargs=-1)
@click.option(
    "-m",
    "--meta-data",
    "meta",
    help="Additional meta-data field to print.",
    multiple=True,
    default=[],
)
@click.option(
    "-l",
    "--limit",
    help="Limit number of returned entries (use 0 for no limit).",
    default=100,
    show_default=True,
    callback=validate_non_negative,
)
@click.option(
    "--uuid",
    "show_uuid",
    is_flag=True,
    help="Include UUID in the output.",
    default=False,
)
def remote_query(
    config: "Config",
    api: RemoteAPI,
    constraints: List[str],
    meta: Tuple[str],
    limit: int,
    show_uuid: bool,
):
    if not constraints:
        raise click.ClickException("At least one constraint must be provided.")

    check_meta_args(meta)
    for constraint in constraints:
        if "=" not in constraint:
            raise click.ClickException(f"Invalid constraint {constraint}.")

    # Date comparison
    try:
        server_constraints, date_constraints = split_date_constraints(constraints)
    except ValueError as err:
        raise click.ClickException(str(err)) from None
    if date_constraints:
        simulations = api.query_simulations(server_constraints, meta, 0)
        simulations, date_notes = filter_by_dates(simulations, date_constraints)
        # Apply limit
        if limit:
            simulations = simulations[:limit]
    else:
        simulations = api.query_simulations(constraints, meta, limit)
        date_notes = []

    names: List[str] = []
    for constraint in constraints:
        name, _ = constraint.split("=")
        names.append(name)
    names += meta

    hints: List[str] = []
    if not simulations:
        try:
            key_types = metadata_key_types(api.list_metadata_keys())
        except APIError:
            # Hints are best effort: without the key types, give none.
            key_types = None
        hints = no_results_hints(server_constraints, key_types)

    print_simulations(
        simulations,
        verbose=config.verbose,
        metadata_names=names,
        show_uuid=show_uuid,
        hints=hints,
    )
    for note in date_notes:
        click.echo(f"Note: {note}")


@remote.group(cls=RemoteSubGroup)
def token():
    """Manage user authentication tokens."""
    pass


@token.command("new", cls=remote_command_cls("token"))
@pass_api
@pass_config
def token_new(config: "Config", api: RemoteAPI):
    """
    Create a new token for the given remote.
    """
    token = api.get_token()
    config.set_option(f"remote.{api.remote}.token", token)
    config.save()
    click.echo(f"Token added for remote {api.remote}.")


@token.command("delete", cls=remote_command_cls("token"))
@pass_api
@pass_config
def token_delete(config: "Config", api: RemoteAPI):
    """
    Delete the existing token for the given remote.
    """
    try:
        config.delete_option(f"remote.{api.remote}.token")
        config.save()
        click.echo(f"Token for remote {api.remote} deleted.")
    except KeyError:
        click.echo(f"No token for remote {api.remote} found.")


@remote.group(cls=RemoteSubGroup)
def admin():
    """Run admin commands on REMOTE SimDB server (requires admin privileges).

    Requires user to have admin privileges on remote.
    """
    pass


@admin.command("set-meta", cls=remote_command_cls("admin"))
@pass_api
@click.argument("sim_id")
@click.argument("key")
@click.argument("value")
@click.option(
    "-t",
    "--type",
    type=click.Choice(["string", "UUID", "int", "float"], case_sensitive=False),
    default="string",
)
def admin_set_meta(api: RemoteAPI, sim_id: str, key: str, value: str, type: str):
    """Add or update a metadata value for the given simulation."""
    new_value: Union[str, uuid.UUID, int, float] = value
    if type == "UUID":
        new_value = uuid.UUID(value)
    elif type == "int":
        new_value = int(value)
    elif type == "float":
        new_value = float(value)
    old_value = api.set_metadata(sim_id, key, new_value)
    if old_value:
        click.echo(f"Update {key} for simulation {sim_id}: {old_value} -> {new_value}")
    else:
        click.echo(f"Added {key} for simulation {sim_id} with value '{new_value}'")


@admin.command("set-status", cls=remote_command_cls("admin"))
@pass_api
@click.argument("sim_id")
@click.argument(
    "value",
    type=click.Choice(
        [str(i).replace("Status.", "") for i in Simulation.Status], case_sensitive=False
    ),
)
def admin_set_status(api: RemoteAPI, sim_id: str, value: str):
    """Update the status metadata value for the given simulation."""
    old_value = api.update_simulation(sim_id, Simulation.Status(value.lower()))
    if old_value:
        click.echo(f"Update status for simulation {sim_id}: {old_value} -> {value}")
    else:
        click.echo(f"Added status for simulation {sim_id} with value '{value}'")


@admin.command("del-meta", cls=remote_command_cls("admin"))
@pass_api
@click.argument("sim_id")
@click.argument("key")
def admin_del_meta(api: RemoteAPI, sim_id: str, key: str):
    """Remove a metadata value for the given simulation."""
    api.delete_metadata(sim_id, key)
    click.echo(f"Deleted {key} for simulation {sim_id}")


@admin.command("delete", cls=remote_command_cls("admin"))
@pass_api
@click.argument("sim_id")
def admin_del_sim(api: RemoteAPI, sim_id: str):
    """Delete a simulation."""
    api.delete_simulation(sim_id)
    click.echo(f"Deleted simulation {sim_id}")
