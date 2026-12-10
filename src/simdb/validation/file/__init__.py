from typing import Optional, Tuple

from .validator_base import FileValidatorBase


def find_file_validator(
    name: str, options: dict
) -> Tuple[Optional[FileValidatorBase], Optional[object]]:
    if name != "ids_validator":
        return None, None

    # Imported here: imas-validator is a server dependency, and the client
    # imports simdb.validation for its metadata checks.
    from .ids_validator import IdsValidator  # noqa: PLC0415

    validator = IdsValidator()
    validate_options = validator.configure(options)
    return validator, validate_options


__all__ = [
    "find_file_validator",
]
