import re

import click

from simdb.cli.transfer_progress import PROGRESS_OPTION, parse_progress_style

from . import pass_config

# Options that only accept some values: option name -> function returning the
# value to store, or raising ValueError with a hint at the valid values.
_VALIDATORS = {
    PROGRESS_OPTION: lambda value: parse_progress_style(value).value,
}


@click.group()
def config():
    """Query/update application configuration."""
    pass


@config.command()
@pass_config
@click.argument("option")
def get(config, option):
    """Get the OPTION."""
    click.echo(config.get_option(option))


@config.command()
@pass_config
@click.argument("option")
@click.argument("value")
def set(config, option, value):
    """Set the OPTION to the given VALUE."""
    validate = _VALIDATORS.get(option.strip().lower())
    if validate is not None:
        try:
            value = validate(value)
        except ValueError as err:
            raise click.BadParameter(str(err), param_hint="VALUE") from None
    config.set_option(option, value)
    config.save()


@config.command()
@pass_config
@click.argument("option")
def delete(config, option):
    """Delete the OPTION."""
    config.delete_option(option)
    config.save()
    click.echo("Success.")


@config.command()
@pass_config
def list(config):
    """List all configurations OPTIONS set."""
    r = re.compile(r"(remote\..*\.token: )(.*)")
    for i in config.list_options():
        m = r.match(i)
        if m:
            i = f"{m[1]}********"
        click.echo(i)


@config.command()
@pass_config
def path(config):
    """Print the location of the user configuration file."""
    click.echo(config.user_config_path)
