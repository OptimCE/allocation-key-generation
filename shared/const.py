from enum import IntEnum, StrEnum


class GenerationStatus(IntEnum):
    PENDING = 0
    SUCCESS = 1
    FAILED = 2


class FeatureName(StrEnum):
    ALGORITHM = "algorithm"
    # SIMULATION = "simulation"  # future


class DataSource(IntEnum):
    """Where a generation's input timeseries comes from.

    FILE is the historical path (a CSV/XLSX uploaded by the manager). CRM
    reads the same numbers straight out of the core database's
    ``meter_consumption`` for one sharing operation over a date range.
    """

    FILE = 1
    CRM = 2


class FileErrorCode(StrEnum):
    """Why the worker could not use an uploaded file (``error_code`` of the run).

    The web app translates these; ``error_params`` carries what the message
    names, and ``error_message`` the technical detail.
    """

    UNSUPPORTED_FORMAT = "FILE_UNSUPPORTED_FORMAT"
    EMPTY = "FILE_EMPTY"
    INJECTION_COLUMN_NOT_FOUND = "FILE_INJECTION_COLUMN_NOT_FOUND"  # columns
    CONSUMER_COLUMNS_MISSING = "FILE_CONSUMER_COLUMNS_MISSING"  # columns
    NON_NUMERIC_VALUE = "FILE_NON_NUMERIC_VALUE"  # column, row
    UNREADABLE = "FILE_UNREADABLE"  # anything else
