"""Pydantic models for the SimDB remote API."""

import base64
import math
from datetime import datetime as dt
from datetime import timezone
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Dict,
    Generic,
    List,
    Literal,
    Optional,
    Tuple,
    TypeVar,
    Union,
)
from urllib.parse import urlencode
from uuid import UUID, uuid1

import numpy as np
from pydantic import (
    BaseModel as _BaseModel,
)
from pydantic import (
    BeforeValidator,
    ConfigDict,
    Field,
    InstanceOf,
    PlainSerializer,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic import (
    RootModel as _RootModel,
)

from simdb.cli.manifest import DataType
from simdb.enums import IngestionStatus
from simdb.imas.utils import FLOAT_MISSING_VALUE, INT_MISSING_VALUE
from simdb.query import QueryType, parse_query_arg

HexUUID = Annotated[UUID, PlainSerializer(lambda x: x.hex, return_type=str)]
"""UUID serialized as a hex string."""


class BaseModel(_BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class RootModel(_RootModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


def _deserialize_custom_uuid(v: Any) -> UUID:
    """Deserialize CustomUUID format back to UUID."""
    if isinstance(v, UUID):
        return v
    if isinstance(v, dict) and "hex" in v:
        return UUID(hex=v["hex"])
    raise ValueError(f"Cannot deserialize {v} to UUID")


CustomUUID = Annotated[
    UUID,
    BeforeValidator(_deserialize_custom_uuid),
    PlainSerializer(lambda x: {"_type": "uuid.UUID", "hex": x.hex}),
]
"""UUID with custom serialization format."""

StatusLiteral = Literal[
    "not validated", "accepted", "failed", "passed", "deprecated", "deleted"
]
"""String representation of a simulation status"""


def _is_valid_float(value: float) -> bool:
    """Return False for NaN, +/-inf and the IMAS empty float."""
    return math.isfinite(value) and value != FLOAT_MISSING_VALUE


def _is_empty_int(value: Any) -> bool:
    """Return True for the IMAS empty int (only for integer values, not floats)."""
    return isinstance(value, (int, np.integer)) and value == INT_MISSING_VALUE


def is_invalid_number(value: Any) -> bool:
    """Return True for a NaN, +/-inf or IMAS empty number: ingest does not record it."""
    if isinstance(value, (float, np.floating)):
        return not _is_valid_float(value)
    return _is_empty_int(value)


def _array_to_range(value: Any, keep_values: bool = False) -> Any:
    """Convert a numeric list or array to a RangeValue (values kept if keep_values)."""
    if value is None:
        return None

    if (
        isinstance(value, dict)
        and "dtype" in value
        and "shape" in value
        and "bytes" in value
    ):
        np_bytes = base64.decodebytes(value["bytes"].encode())
        return _array_to_range(
            np.frombuffer(np_bytes, dtype=value["dtype"]), keep_values
        )

    if isinstance(value, np.ndarray):
        value = _array_to_range(value.tolist(), keep_values)

    if isinstance(value, (list, tuple)):
        if len(value) == 0:
            return value

        # values keeps the array's positions: None for empty, NaN and inf elements
        samples = [v for v in value if not _is_empty_int(v)]
        if all(
            isinstance(v, (int, np.integer)) and not isinstance(v, bool)
            for v in samples
        ):
            # IMAS INT_1D quantities, such as summary boundary.type, stay integers
            values = [None if _is_empty_int(v) else int(v) for v in value]
        else:
            try:
                floats = [None if _is_empty_int(v) else float(v) for v in value]
            except (TypeError, ValueError):
                return value
            values = [
                v if v is not None and _is_valid_float(v) else None for v in floats
            ]
        valid = [v for v in values if v is not None]
        if not valid:
            return None
        return RangeValue(
            min=min(valid), max=max(valid), values=values if keep_values else None
        )

    return value


def drop_values(value: Any) -> Any:
    """Remove the values from a RangeValue (or range dict), keeping min and max."""
    if isinstance(value, RangeValue):
        return (
            value if value.values is None else RangeValue(min=value.min, max=value.max)
        )
    if isinstance(value, dict):
        if "min" in value and "max" in value and "values" in value:
            return {k: v for k, v in value.items() if k != "values"}
        return {k: drop_values(v) for k, v in value.items()}
    return value


class RangeValue(BaseModel):
    """A numeric range with min and max, and optionally all the values."""

    model_config = ConfigDict(extra="forbid")

    min: Union[int, float]
    max: Union[int, float]
    values: Optional[List[Optional[Union[int, float]]]] = None
    """All values in order (None for empty/NaN/inf); only set with keep_values."""

    @model_serializer(mode="wrap")
    def _drop_none(self, handler: SerializerFunctionWrapHandler) -> Any:
        data = handler(self)
        if isinstance(data, dict) and data.get("values") is None:
            data.pop("values", None)
        return data


class StatusPatchData(BaseModel):
    """Post data for updating simulation status."""

    status: StatusLiteral
    """New simulation status."""


class SimulationDeleteQuery(BaseModel):
    """Query parameters for DELETE v1.x/simulation/{uuid}."""

    force: bool = False
    """When true, delete the simulation even if its ingestion is still in a
    non-terminal state."""


class DeletedSimulation(BaseModel):
    """Reference to a deleted simulation."""

    simulation: UUID
    """UUID of the deleted simulation."""
    files: List[str]
    """List of deleted file paths."""


class SimulationDeleteResponse(BaseModel):
    """Response from DELETE v1.2/simulations/{uuid}."""

    deleted: DeletedSimulation
    """Reference to the deleted simulation."""


class FileData(BaseModel):
    """Model representing a file in the system."""

    type: Literal["UNKNOWN", "UUID", "FILE", "IMAS"]
    """File type."""
    uri: str
    """URI to the file location."""
    uuid: CustomUUID = Field(default_factory=lambda: uuid1())
    """Unique identifier for the file."""
    checksum: str
    """Checksum of the file."""
    datetime: dt
    """Timestamp of the file."""
    usage: Optional[str] = None
    """File usage description."""
    purpose: Optional[str] = None
    """Purpose of the file."""
    sensitivity: Optional[str] = None
    """Sensitivity level of the file."""
    access: Optional[str] = None
    """Access permissions."""
    embargo: Optional[str] = None
    """Embargo information."""


class FileDataList(RootModel):
    """List of FileData items."""

    root: List[FileData] = []

    def __getitem__(self, item) -> FileData:
        """Allow indexing on the list."""
        return self.root[item]


def _deserialize_numpy(v: Any) -> Any:
    if isinstance(v, np.ndarray):
        return v
    if isinstance(v, dict) and v.get("_type") == "numpy.ndarray":
        np_bytes = base64.b64decode(v["bytes"].encode())
        arr = np.frombuffer(np_bytes, dtype=v["dtype"])
        if "shape" in v:
            arr = arr.reshape(v["shape"])
        return arr
    raise ValueError(f"Cannot deserialize {v} to np.ndarray")


def _serialize_numpy(o: np.ndarray) -> dict:
    """Serialize numpy arrays to dict format for the web dashboard."""
    encoded_bytes = base64.b64encode(o.tobytes()).decode()
    return {
        "_type": "numpy.ndarray",
        "dtype": o.dtype.name,
        "shape": o.shape,
        "bytes": encoded_bytes,
    }


NumpyArray = Annotated[
    InstanceOf[np.ndarray],
    BeforeValidator(_deserialize_numpy),
    PlainSerializer(_serialize_numpy, return_type=dict),
]


MetadataValue = Union[
    CustomUUID,
    str,
    int,
    float,
    bool,
    RangeValue,
    list,
    dict,
    NumpyArray,
    None,
]
"""Supported types for simulation metadata values. RangeValue, numpy arrays and
scalars are automatically converted to their plain Python equivalents before
validation."""


IDS_LIST_KEYS: Tuple[str, ...] = ("ids", "input_ids")
"""Metadata keys whose value is a list of IDS names."""


def coerce_ids_list(value: Any) -> Any:
    """Repair an IDS list written as the display string ``"[a, b, c]"``.

    SimDB <= 1.2 stored the :data:`IDS_LIST_KEYS` metadata that way rather than as a
    list (#119), so both forms have to be accepted wherever such a value crosses into
    the models. Values that are not strings are returned unchanged.

    Kept as a single definition because it is applied at three separate boundaries:
    :meth:`MetadataData.fix_ids_list_string` on the way out to the API,
    ``Simulation._set_metadata_dict`` on the way in to the ORM, and the
    ``a3f1c7d94e02`` migration for rows already at rest. The migration carries its own
    copy on purpose -- migrations must stay frozen against later changes here.
    """
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return [name.strip() for name in text.split(",") if name.strip()]


class MetadataData(BaseModel):
    """Key-value pair for simulation metadata."""

    element: str
    """Metadata key/name."""
    value: MetadataValue
    """Metadata value."""

    @model_validator(mode="before")
    @classmethod
    def convert_array_to_range(cls, data: Any) -> Any:
        """Convert numpy arrays and lists containing numeric data to RangeValue."""
        if isinstance(data, dict) and "value" in data:
            data["value"] = _array_to_range(data["value"])
        return data

    @model_validator(mode="before")
    @classmethod
    def fix_ids_list_string(cls, data: Any) -> Any:
        """Convert funky ids list strings to actual lists.

        Applies to every key in :data:`IDS_LIST_KEYS`; see :func:`coerce_ids_list`.
        """
        if (
            isinstance(data, dict)
            and "value" in data
            and "element" in data
            and data["element"] in IDS_LIST_KEYS
        ):
            data["value"] = coerce_ids_list(data["value"])
        return data

    def as_dict(self) -> dict:
        """Convert to dictionary."""
        return {self.element: self.value}

    def as_querystring(self) -> str:
        """Convert to URL query string."""
        return urlencode(self.as_dict())


class MetadataPatchData(BaseModel):
    """Data for patching a metadata entry."""

    key: str
    """Metadata key to update."""
    value: str
    """New value for the metadata key."""


class MetadataDeleteData(BaseModel):
    """Data for deleting a metadata entry."""

    key: str
    """Metadata key to delete."""


class MetadataDataList(RootModel):
    """List of MetadataData items."""

    root: List[MetadataData] = []

    def __getitem__(self, item) -> MetadataData:
        """Allow indexing on the list."""
        return self.root[item]

    def as_dict(self) -> dict:
        """Convert all metadata to dictionary."""
        return {m.element: m.value for m in self.root}

    @model_validator(mode="before")
    @classmethod
    def parse_dictionary(cls, data: Any):
        """Parse dictionary to list of MetadataData."""
        if isinstance(data, dict):
            return [{"element": k, "value": v} for (k, v) in data.items()]
        return data

    def as_querystring(self) -> str:
        """Convert to URL query string."""
        return urlencode(self.as_dict())


class MetadataDeleteResponse(BaseModel):
    pass


class MetadataKeyInfo(BaseModel):
    """Information about a metadata key."""

    name: str
    """Metadata key name."""
    type: str
    """Python type name of the metadata value."""


class MetadataKeyInfoList(RootModel):
    """List of metadata key info items."""

    root: List[MetadataKeyInfo] = []


class MetadataValueList(RootModel):
    """List of metadata values for a given key."""

    root: List[MetadataValue] = []


class SimulationReference(BaseModel):
    """Reference to a simulation."""

    uuid: CustomUUID
    """UUID of the simulation."""
    alias: Optional[str] = None
    """Alias of the simulation."""


class SimulationData(BaseModel):
    """Core simulation data."""

    uuid: CustomUUID = Field(default_factory=lambda: uuid1())
    """Unique identifier of the simulation."""
    alias: Optional[str] = None
    """Human-readable alias."""
    datetime: dt = Field(default_factory=lambda: dt.now(timezone.utc))
    """Creation timestamp."""
    inputs: FileDataList = FileDataList()
    """List of input files."""
    outputs: FileDataList = FileDataList()
    """List of output files."""
    metadata: MetadataDataList = MetadataDataList()
    """Simulation metadata."""


class SimulationDataResponse(SimulationData):
    """Simulation data with parent/child references."""

    parents: List[SimulationReference]
    """Parent simulations."""
    children: List[SimulationReference]
    """Child simulations."""


class SimulationPatchResponse(BaseModel):
    pass


class SimulationPostData(BaseModel):
    """Data for creating a new simulation."""

    simulation: SimulationData
    """The simulation data to create."""
    add_watcher: bool
    """Whether to add a watcher for this simulation."""
    uploaded_by: Optional[str] = None
    """User who uploaded the simulation."""
    keep_values: bool = False
    """Ask the server to store array values, not only min and max."""


class ValidationResult(BaseModel):
    """Result of simulation validation."""

    passed: bool
    """Whether validation passed."""
    error: Optional[str] = None
    """Error message if validation failed."""


class SimulationPostResponse(BaseModel):
    """Response from creating a simulation."""

    ingested: HexUUID
    """UUID of the ingested simulation."""
    error: Optional[str] = None
    """Error message if ingestion failed."""
    validation: Optional[ValidationResult] = None
    """Validation result."""


class SimulationListItem(BaseModel):
    """Summary of a simulation for list views."""

    uuid: CustomUUID
    """UUID of the simulation."""
    alias: Optional[str] = None
    """Alias of the simulation."""
    datetime: str
    """Creation timestamp."""
    metadata: MetadataDataList = MetadataDataList()
    """Simulation metadata."""


T = TypeVar("T")
"""Type variable for generic paginated responses."""


class PaginatedResponse(BaseModel, Generic[T]):
    """Generic paginated response wrapper."""

    count: int
    """Total number of items."""
    page: int
    """Current page number."""
    limit: int
    """Number of items per page."""
    results: List[T]
    """List of results for this page."""


class PaginationData(BaseModel):
    """Pagination parameters from request headers.

    Fields are populated from HTTP headers. The field aliases match the
    lowercased header names as provided by Werkzeug / ``_validate_param``.
    Use ``model_validate`` with ``by_alias=False`` (the default) or pass a
    dict with the alias keys; Pydantic will resolve them via the
    ``model_config`` ``populate_by_name=True`` setting.
    """

    model_config = ConfigDict(populate_by_name=True, use_attribute_docstrings=True)

    limit: int = Field(100, alias="simdb-result-limit")
    """Number of items per page."""
    page: int = Field(1, alias="simdb-page")
    """Current page number."""
    sort_by: str = Field("", alias="simdb-sort-by")
    """Field to sort by."""
    sort_asc: bool = Field(False, alias="simdb-sort-asc")
    """Whether to sort ascending."""


class SimulationTraceData(SimulationData):
    """Simulation data with status history."""

    status: Optional[StatusLiteral] = None
    """Current status of the simulation."""
    passed_on: Optional[Any] = None
    """Timestamp when status changed to passed."""
    failed_on: Optional[Any] = None
    """Timestamp when status changed to failed."""
    deprecated_on: Optional[Any] = None
    """Timestamp when status changed to deprecated."""
    accepted_on: Optional[Any] = None
    """Timestamp when status changed to accepted."""
    not_validated_on: Optional[Any] = None
    """Timestamp when status changed to not validated."""
    deleted_on: Optional[Any] = None
    """Timestamp when status changed to deleted."""
    replaces: Optional["SimulationTraceData"] = None
    """Simulation this one replaces."""
    replaces_reason: Optional[Any] = None
    """Reason for replacement."""


class ChunkInfo(BaseModel):
    """Information about a single chunk in a chunked file upload."""

    chunk_size: int
    """Length of the chunk."""
    chunk: int
    """Index of the chunk."""
    num_chunks: Optional[int] = 1
    """Total amount of chunks in the file."""


class ChunkInfoDict(RootModel):
    """Dictionary mapping file UUID hex to chunk info."""

    root: Dict[str, ChunkInfo]


class FileUploadData(BaseModel):
    """Data payload for file chunk upload (sent as JSON in 'data' field)."""

    simulation: SimulationData
    """The simulation the file belongs to."""
    file_type: str
    """Type of the file."""
    chunk_info: Optional[Dict[str, ChunkInfo]] = None
    """Info about the chunk."""


class FilesGetResponse(RootModel):
    """Response from the get files endpoint."""

    root: List[FileData]
    """List of files."""


class FileInfo(BaseModel):
    """Information about a single file on disk."""

    path: Path
    """Path to the file."""
    checksum: str
    """Checksum of the file."""


class FileGetDataResponse(FileData):
    """Response from the get file data endpoint, extending FileData with disk info."""

    files: List[FileInfo]
    """List of file info entries for the files on disk."""


class FileUploadResponse(BaseModel):
    """Response from file upload/chunk upload endpoint."""

    pass


class FileRegistrationItem(BaseModel):
    """A single file entry in the file registration payload."""

    chunks: Optional[int] = None
    """The amount of chunks to be processed.

    Only sent for plain file uploads; omitted for IMAS registrations, where a
    single item covers the many files pushed under one UUID."""
    file_type: str
    """The file type."""
    file_uuid: HexUUID
    """The UUID of the file."""
    ids_list: Optional[List[Any]] = None
    """List of IDS names associated with the file."""


class FileRegistrationData(BaseModel):
    """Payload for final file registration after chunk uploads."""

    simulation: SimulationData
    """The simulation the files belong to."""
    obj_type: DataType
    """The type of the data object being registered."""
    files: List[FileRegistrationItem]
    """List of file registration items."""


class FileRegistrationResponse(BaseModel):
    """Response from file registration endpoint."""

    pass


class WatcherReference(BaseModel):
    """An watcher entry reference."""

    simulation: HexUUID
    """Simulation UUID the watcher has been added to."""
    watcher: str
    """Username of the added watcher."""


class WatcherPostResponse(BaseModel):
    """Response from the add watcher endpoint."""

    added: WatcherReference
    """The added watcher data."""


class WatcherPostRequest(BaseModel):
    """Payload for adding a watcher to a simulation."""

    user: Optional[str]
    """Username of the watcher, defaults to the signed in user."""
    email: Optional[str]
    """Email of the watcher, defaults to the signed in user."""
    notification: Literal["VALIDATION", "REVISION", "OBSOLESCENCE", "ALL"]
    """Notificaiton type of the watcher."""


class WatcherData(BaseModel):
    """Payload describing a watcher."""

    username: str
    """Username of the watcher."""
    email: str
    """Email address of the watcher."""
    notification: Literal["V", "R", "O", "A"]
    """Notification type of the watcher.
        Types are: V(alidation), R(evision), O(bsolescence) and A(ll)
    """


class WatcherGetResponse(RootModel):
    """Response from the get watchers endpoint."""

    root: List[WatcherData]


class WatcherDeleteRequest(BaseModel):
    """Payload for deleting a watcher from a simulation."""

    user: Optional[str] = None
    """Username to delete from the watchers, defaults to the signed in user."""


class WatcherDeleteResponse(BaseModel):
    """Response from the delete watchers endpoint."""

    removed: WatcherReference
    """Reference to the deleted wacher."""


class StagingDirectoryResponse(BaseModel):
    """Response from the get staging dir endpoint."""

    staging_dir: Path
    """Path to the staging dir."""


class ImasDataQueryParams(BaseModel):
    """Query parameters for the IMAS field-data endpoint."""

    path: str
    """Full IDS path including IDS name and optional occurrence."""

    dd_version: Optional[str] = None
    """When provided, explicitly convert the loaded IDS to this DD version
    string (e.g. ``"3.42.0"``) using :func:`imas.convert_ids` after
    reading.  When omitted, data is returned in its stored DD version."""

    @field_validator("path", mode="before")
    @classmethod
    def _strip_path(cls, v: Any) -> str:
        v = str(v).strip()
        if not v:
            raise ValueError("must not be empty")
        return v


class SimulationQueryParams(BaseModel):
    """Metadata filters for the simulation-list endpoint.

    Every query parameter is treated as a metadata constraint: the parameter
    name is a metadata key and its value is a query expression (for example
    ``status=passed`` or ``runtime=gt:100``). The same key may be supplied more
    than once to apply several constraints. The ``alias`` and ``uuid`` keys are
    declared explicitly because they filter on a simulation's identity and are
    not reported as additional metadata columns in the response. Any other
    (arbitrary) key is accepted and captured as an extra field.
    """

    model_config = ConfigDict(extra="allow", use_attribute_docstrings=True)

    alias: Optional[str] = None
    """Filter by simulation alias."""

    uuid: Optional[str] = None
    """Filter by simulation UUID."""

    def constraints(self) -> Tuple[List[str], List[Tuple[str, str, QueryType]]]:
        """Parse the query parameters into metadata query constraints.

        Returns a ``(names, constraints)`` pair where *names* is the list of
        metadata keys to include in the response (every filtered key except the
        identity keys ``alias`` and ``uuid``) and *constraints* is the list of
        ``(key, value, type)`` tuples to query the database with.
        """
        # Arbitrary metadata keys arrive as extra fields; the identity keys are
        # declared fields, so merge them back in before building constraints.
        filters = dict(self.model_extra or {})
        for key in ("alias", "uuid"):
            value = getattr(self, key)
            if value is not None:
                filters[key] = value

        names: List[str] = []
        constraints: List[Tuple[str, str, QueryType]] = []
        for name, raw in filters.items():
            if name not in ("alias", "uuid"):
                names.append(name)
            values = raw if isinstance(raw, list) else [raw]
            for value in values:
                constraint = parse_query_arg(str(value))
                if constraint[0] or constraint[1] == QueryType.EXIST:
                    constraints.append((name, *constraint))
        return names, constraints


class QuantityData(BaseModel):
    """A named, unit-bearing data quantity (field value or coordinate)."""

    name: str
    """IDS path of this quantity relative to the IDS root"""
    units: str
    """Physical units of the quantity"""
    data: Any
    """Data value: a Python scalar for 0-D quantities, or a nested list for
    arrays. """


class ImasDataResponse(BaseModel):
    """Response from the IMAS field-data endpoint."""

    simulation: str
    """UUID of the simulation."""
    path: str
    """Requested IDS path."""
    occurrence: int
    """IDS occurrence index."""
    field: QuantityData
    """The requested quantity"""
    coordinates: List[QuantityData]
    """Coordinates for each dimension of *field*, in dimension order."""


class IndexResponse(BaseModel):
    """Response from an API index endpoint.

    Both the server root (``/``) and the versioned API roots (``/v1.x/``) are
    described by this model; each populates only the fields it provides, so every
    field carries a default.
    """

    api: Optional[str] = None
    """Name of the API."""
    api_version: Optional[str] = None
    """Version of the API served by this endpoint."""
    server_version: Optional[str] = None
    """Version of the SimDB server."""
    endpoints: List[str] = []
    """URLs of the endpoints provided by this endpoint."""
    documentation: Optional[str] = None
    """URL of the API documentation."""
    authentication: Optional[str] = None
    """Name of the authenticator the server uses by default."""
    authenticators: List[str] = []
    """Names of all the authenticators the server accepts."""


class TokenResponse(BaseModel):
    """Response from the get token endpoint."""

    token: str
    """The JWT token to authenticate subsequent requests with."""
    status: Optional[str] = None
    """Status of the token request."""


class UploadOptions(BaseModel):
    """Response from the upload options endpoint.

    Describes how the server expects simulation data to be uploaded.
    """

    copy_files: bool = True
    """Whether files have to be uploaded to the server."""
    copy_ids: bool = True
    """Whether IMAS data has to be uploaded to the server."""
    auto_validate: bool = True
    """Whether simulations are validated against the server schemas on push."""
    keep_values: bool = False
    """Whether the server stores array values when an upload asks for it."""


class ValidationSchemaList(RootModel):
    """Response from the validation schema endpoint."""

    root: List[Dict[str, Any]] = []
    """The validation schemas the server validates simulations against."""


class ErrorResponse(BaseModel):
    """Response model for server errors."""

    error: str
    """Error description."""


class SimulationStatusResponse(BaseModel):
    """Response from the get simulation status endpoint."""

    status: IngestionStatus
