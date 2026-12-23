"""IMAS v1.3 simulation data endpoint: /data."""

import logging
import multiprocessing
import os
import re
import sys
import tempfile
import traceback
from multiprocessing.process import BaseProcess
from typing import Annotated, Any, Callable, NamedTuple, Optional, Union

import imas
import numpy as np
from flask_restx import Namespace, Resource
from imas import IDSFactory
from imas.ids_convert import dd_version_map_from_factories
from imas.ids_defs import EMPTY_FLOAT
from imas.ids_path import IDSPath
from imas.ids_primitive import IDSPrimitive
from imas.ids_toplevel import IDSToplevel

from simdb.cli.manifest import DataType
from simdb.database import DatabaseError
from simdb.imas.utils import (
    IMAS_LOCK,
    ImasError,
    SimDBUrl,
    open_imas,
)
from simdb.remote.core.auth import User, requires_auth
from simdb.remote.core.pydantic_utils import (
    Query,
    ResponseException,
    ServerException,
    pydantic_validate,
)
from simdb.remote.core.typing import current_app
from simdb.remote.models import ImasDataQueryParams, ImasDataResponse, QuantityData

api = Namespace("data", path="/")
logger = logging.getLogger(__name__)


# Helpers


def _to_python(value: Any) -> Any:
    """Convert a value returned by IDSPrimitive.value to a JSON-serialisable
    Python object."""
    if isinstance(value, np.ndarray):
        flat = value.tolist()

        def _clean(v):
            if isinstance(v, float) and (
                v != v or v == float("inf") or v == float("-inf") or v == EMPTY_FLOAT
            ):
                return None
            if isinstance(v, list):
                return [_clean(x) for x in v]
            return v

        return _clean(flat)
    return value


def _parse_ids_path(path: str) -> tuple:
    """Parse ``ids_name[:occurrence][/ids_path]`` into a 3-tuple"""
    head, _, ids_path = path.partition("/")
    if ":" in head:
        ids_name, occ_str = head.split(":", 1)
        try:
            occurrence = int(occ_str)
        except ValueError as exc:
            raise ValueError(
                f"Invalid occurrence in path '{path}': '{occ_str}'"
            ) from exc
    else:
        ids_name, occurrence = head, 0
    return ids_name, occurrence, _metadata_indices_to_ids_path(ids_path)


def _metadata_indices_to_ids_path(ids_path: str) -> str:
    """Convert 1-based SimDB metadata indices (``ec#1``) to IDS path indices
    (``ec[0]``)."""

    def to_index(match: re.Match) -> str:
        index = int(match.group(1))
        if index < 1:
            raise ValueError(f"Invalid index '#{index}' in path '{ids_path}'")
        return f"[{index - 1}]"

    return re.sub(r"#(\d+)(?=/|$)", to_index, ids_path)


def _get_coordinates(node: IDSPrimitive, ids_name: str) -> list:
    """Return a :class:`QuantityData` for each coordinate dimension of *node*."""
    coords = []
    for i in range(node.metadata.ndim):
        coord = node.coordinates[i]
        if isinstance(coord, IDSPrimitive) and coord.has_value:
            coords.append(
                QuantityData(
                    name=f"{ids_name}/{coord._path}",
                    units=coord.metadata.units or "",
                    data=_to_python(coord.value),
                )
            )
        elif isinstance(coord, IDSPrimitive):
            coords.append(
                QuantityData(
                    name=f"dim_{i + 1}",
                    units="",
                    data=list(range(node.shape[i])),
                )
            )
        else:
            # Index-based coordinate: coord is already a numpy arange
            coords.append(
                QuantityData(
                    name=f"dim_{i + 1}",
                    units="",
                    data=coord.tolist(),
                )
            )
    return coords


def _resolve_renamed_ids_path(
    ids_obj: Any, ids_name: str, ids_path: str
) -> Optional[str]:
    """Return the stored DD path for a requested current-DD path, if renamed."""
    if not ids_path:
        return None

    stored_version = getattr(ids_obj, "_version", None) or getattr(
        ids_obj, "_dd_version", None
    )
    if not stored_version:
        return None
    return _renamed_path(ids_name, IDSFactory().version, stored_version, ids_path)


_PATH_INDEX = re.compile(r"\[[^\]]*\]|\([^)]*\)")


def _renamed_path(
    ids_name: str, from_version: str, to_version: str, path: str
) -> Optional[str]:
    """Return the name of *path* (a path in *from_version*) in *to_version*, if
    it was renamed between the two versions; element indices are kept."""
    if from_version == to_version:
        return None
    ddmap, from_is_older = dd_version_map_from_factories(
        ids_name, IDSFactory(from_version), IDSFactory(to_version)
    )
    mapping = ddmap.old_to_new if from_is_older else ddmap.new_to_old
    unindexed = _PATH_INDEX.sub("", path)
    renamed = mapping.path.get(unindexed)
    if not isinstance(renamed, str) or renamed == unindexed:
        return None
    return _with_indices(path, renamed)


def _with_indices(indexed_path: str, path: str) -> Optional[str]:
    """Copy the element indices of *indexed_path* onto the same segments of
    *path*, or return None if the two paths have different depths."""
    source, target = indexed_path.split("/"), path.split("/")
    if len(source) != len(target):
        return None if _PATH_INDEX.search(indexed_path) else path
    return "/".join(
        name + "".join(_PATH_INDEX.findall(segment))
        for segment, name in zip(source, target)
    )


def _copy_ids_properties(src_props: Any, dst_props: Any) -> None:
    """Copy all populated scalar fields from *src_props* to *dst_props*."""
    for field in src_props._children:
        src_node = getattr(src_props, field)
        if isinstance(src_node, IDSPrimitive) and src_node.has_value:
            getattr(dst_props, field).value = src_node.value


def _set_path_value(ids: IDSToplevel, node_path: Any, value: Any) -> None:
    """Generic function to write *value* into *ids* at *node_path* considering
    IDSStructArray.
    """
    p = IDSPath(str(node_path))
    current: Any = ids

    # allocate all intermediate nodes (structs and arrays) along the path
    for part, idx in zip(p.parts[:-1], p.indices[:-1]):
        child = getattr(current, part)
        if isinstance(idx, int):
            if len(child) <= idx:
                child.resize(idx + 1)
            current = child[idx]
        else:
            current = child
    # set the value at the leaf node, allocating array if needed
    last_part, last_idx = p.parts[-1], p.indices[-1]
    if isinstance(last_idx, int):
        child = getattr(current, last_part)
        if len(child) <= last_idx:
            child.resize(last_idx + 1)
        child[last_idx].value = value
    else:
        getattr(current, last_part).value = value


def _build_nonlazy_ids(
    lazy_ids: Any,
    ids_name: str,
    resolved_node: IDSPrimitive,
    stored_version: str,
) -> IDSToplevel:
    """Return a non-lazy IDS in *stored_version* holding *resolved_node* and its
    populated coordinates (e.g. ``time``), so they survive the DD conversion."""
    nonlazy: IDSToplevel = IDSFactory(stored_version).new(ids_name)
    _copy_ids_properties(lazy_ids.ids_properties, nonlazy.ids_properties)
    for i in range(resolved_node.metadata.ndim):
        coord = resolved_node.coordinates[i]
        if isinstance(coord, IDSPrimitive) and coord.has_value:
            _set_path_value(nonlazy, coord._path, coord.value)
    _set_path_value(nonlazy, resolved_node._path, resolved_node.value)
    return nonlazy


def _get_ids_node(
    entry,
    ids_name: str,
    occurrence: int,
    ids_path: str,
    dd_version: "str | None" = None,
) -> IDSPrimitive:
    """Return the :class:`IDSPrimitive` leaf node at *ids_path* inside *ids_name*.

    Args:
        entry: Open IMAS data entry.
        ids_name: Name of the IDS to read.
        occurrence: Occurrence index of the IDS.
        ids_path: Slash-separated path within the IDS to the leaf node.
        dd_version: When provided, convert the field value to this DD
            version (e.g. ``"3.42.0"`` or ``"4.1.1"``) before returning.
    """
    ids_obj = entry.get(
        ids_name,
        occurrence,
        lazy=True,
        autoconvert=False,
        ignore_unknown_dd_version=True,
    )
    try:
        node = ids_obj[ids_path] if ids_path else ids_obj
    except (AttributeError, IndexError, KeyError) as exc:
        renamed_path = _resolve_renamed_ids_path(ids_obj, ids_name, ids_path)
        if not renamed_path:
            raise exc
        if dd_version is None:
            _dd_version = getattr(ids_obj, "_version", None) or getattr(
                ids_obj, "_dd_version", "unknown"
            )
            raise ValueError(
                f"Path '{ids_path}' does not exist in the stored DD version "
                f"({_dd_version})"
                f" but is known under the name '{renamed_path}' in that version. "
                f"Pass dd_version to request an explicit DD conversion. "
                f"Original error: {type(exc).__name__}: {exc}"
            ) from exc
        try:
            node = ids_obj[renamed_path]
        except (AttributeError, IndexError, KeyError):
            raise exc from None

    if dd_version is not None:
        stored_version = (
            getattr(ids_obj, "_version", None)
            or getattr(ids_obj, "_dd_version", None)
            or entry.factory.version
        )
        minimal = _build_nonlazy_ids(ids_obj, ids_name, node, stored_version)
        converted = imas.convert_ids(minimal, dd_version)
        try:
            node = converted[ids_path] if ids_path else converted
        except (AttributeError, IndexError, KeyError):
            converted_path = _renamed_path(
                ids_name, stored_version, dd_version, str(node._path)
            )
            if not converted_path:
                raise
            node = converted[converted_path]

    if not isinstance(node, IDSPrimitive):
        raise ValueError(
            f"path does not point to a scalar/array leaf "
            f"(reached {type(node).__name__}); add more path segments"
        )
    if not node.has_value:
        raise ValueError("field is not populated (no data written)")
    return node


def _open_in_stored_dd_version(uri: SimDBUrl, ids_name: str, occurrence: int):
    """Open *uri*; remote (UDA) entries are opened in the IDS's stored DD version."""
    entry = open_imas(uri)
    if not uri.host:
        return entry
    try:
        ids_obj = entry.get(
            ids_name,
            occurrence,
            lazy=True,
            autoconvert=False,
            ignore_unknown_dd_version=True,
        )
        stored_version = str(ids_obj.ids_properties.version_put.data_dictionary)
    except Exception as exc:
        logger.warning("Could not read the stored DD version of %s: %s", uri, exc)
        return entry
    if not stored_version or stored_version == entry.factory.version:
        return entry
    try:
        stored_entry = open_imas(uri, dd_version=stored_version)
    except ImasError as exc:
        logger.warning("Could not open %s in DD %s: %s", uri, stored_version, exc)
        return entry
    entry.close()
    return stored_entry


def _read_quantity(
    uri: SimDBUrl,
    ids_name: str,
    occurrence: int,
    ids_path: str,
    dd_version: Optional[str],
) -> tuple[QuantityData, list]:
    """Read the node at *ids_path* and its coordinates from the IMAS data at *uri*."""
    with IMAS_LOCK:
        entry = _open_in_stored_dd_version(uri, ids_name, occurrence)
        with entry:
            node = _get_ids_node(
                entry, ids_name, occurrence, ids_path, dd_version=dd_version
            )
            coordinates = _get_coordinates(node, ids_name)
            field = QuantityData(
                name=f"{ids_name}/{node._path}",
                units=node.metadata.units or "",
                data=_to_python(node.value),
            )
    return field, coordinates


def _to_http_error(
    exc: Exception, path: str
) -> Union[ResponseException, ServerException]:
    """Map an exception raised while reading IMAS data to an HTTP error."""
    if isinstance(exc, (ResponseException, ServerException)):
        return exc
    if isinstance(exc, (ValueError, AttributeError, IndexError, KeyError)):
        return ResponseException(
            f"Invalid IDS path '{path}': {type(exc).__name__}: {exc}"
        )
    if isinstance(exc, ImasError):
        return ServerException(f"Failed to open IMAS data: {type(exc).__name__}: {exc}")
    msg = str(exc)
    if "is empty" in msg or "not found" in msg.lower():
        return ResponseException(f"{type(exc).__name__}: {msg}", 404)
    return ServerException(f"{type(exc).__name__}: {msg}")


# Seconds to wait for a subprocess read before giving up
SUBPROCESS_READ_TIMEOUT = 300


def _subprocess_main(conn, func: Callable, args: tuple, path: str) -> None:
    """Subprocess entry point: send the result of ``func(*args)`` through *conn*."""
    try:
        with tempfile.TemporaryDirectory() as cache_dir:
            # Private cache so concurrent processes never share IDSDef.xml files
            os.environ["XDG_CACHE_HOME"] = cache_dir
            try:
                conn.send(("ok", func(*args)))
            except Exception as exc:
                err = _to_http_error(exc, path)
                if isinstance(err, ServerException):
                    traceback.print_exception(exc, file=sys.stderr)
                conn.send(
                    (
                        "error",
                        isinstance(err, ServerException),
                        err.message,
                        err.return_code,
                    )
                )
    finally:
        conn.close()


_forkserver_unavailable = False


def _start_process(target: Callable, args: tuple) -> BaseProcess:
    """Start ``target(*args)`` in a process forked from a fork server that has
    imported this module, or in a spawned process if no fork server can run."""
    global _forkserver_unavailable
    if not _forkserver_unavailable:
        try:
            ctx = multiprocessing.get_context("forkserver")
            ctx.set_forkserver_preload([__name__])
            process = ctx.Process(target=target, args=args)
            process.start()
            return process
        except (ValueError, OSError, EOFError) as exc:
            _forkserver_unavailable = True
            logger.warning("Fork server unavailable, spawning processes: %s", exc)
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    return process


def _run_in_subprocess(
    func: Callable, *args: Any, path: str, timeout: Optional[float] = None
) -> Any:
    """Return ``func(*args)`` computed in a new process.

    *func* must be importable from a module; errors are raised as
    :class:`ResponseException` or :class:`ServerException`.
    """
    if timeout is None:
        timeout = SUBPROCESS_READ_TIMEOUT
    receiver, sender = multiprocessing.Pipe(duplex=False)
    process = _start_process(_subprocess_main, (sender, func, args, path))
    sender.close()
    try:
        if not receiver.poll(timeout):
            raise ServerException(f"Timed out after {timeout} s reading IMAS data")
        try:
            result = receiver.recv()
        except EOFError:
            process.join(5)
            raise ServerException(
                f"IMAS read process exited unexpectedly (exit code {process.exitcode})"
            ) from None
    finally:
        receiver.close()
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join()
    if result[0] == "ok":
        return result[1]
    _, is_server_error, message, return_code = result
    if is_server_error:
        raise ServerException(message, return_code)
    raise ResponseException(message, return_code)


class _SimulationImasFile(NamedTuple):
    simulation: Any
    imas_file: Any


def _get_simulation_and_imas_file(sim_id: str) -> _SimulationImasFile:
    try:
        simulation = current_app.db.get_simulation(sim_id)
    except DatabaseError as exc:
        raise ResponseException(str(exc), 404) from exc

    imas_outputs = [f for f in simulation.outputs if f.type == DataType.IMAS]
    if not imas_outputs:
        raise ResponseException(f"Simulation {sim_id} has no IMAS output files", 404)

    return _SimulationImasFile(simulation, imas_outputs[0])


# Endpoints


@api.route("/simulation/<path:sim_id>/data")
class SimulationImasData(Resource):
    @requires_auth()
    @pydantic_validate(api)
    def get(
        self,
        sim_id: str,
        user: User,
        params: Annotated[ImasDataQueryParams, Query()],
    ) -> ImasDataResponse:
        """Return the value at a given IDS path for a simulation's IMAS output."""
        result = _get_simulation_and_imas_file(sim_id)

        try:
            ids_name, occurrence, ids_path = _parse_ids_path(params.path)
        except ValueError as exc:
            raise ResponseException(str(exc)) from exc

        imas_uri = SimDBUrl(str(result.imas_file.uri))
        if imas_uri.host and "cache_mode" not in dict(imas_uri.query_params()):
            imas_uri = SimDBUrl(str(imas_uri) + "&cache_mode=none")
        read_args = (imas_uri, ids_name, occurrence, ids_path, params.dd_version)
        if imas_uri.host:
            # UDA keeps per-process connection state, so read in a new process
            field, coordinates = _run_in_subprocess(
                _read_quantity, *read_args, path=params.path
            )
        else:
            try:
                field, coordinates = _read_quantity(*read_args)
            except Exception as exc:
                raise _to_http_error(exc, params.path) from exc

        return ImasDataResponse(
            simulation=str(result.simulation.uuid),
            path=params.path,
            occurrence=occurrence,
            field=field,
            coordinates=coordinates,
        )
