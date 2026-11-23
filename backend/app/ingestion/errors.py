class IngestError(Exception):
    """Base class for ingestion failures caused by the submitted source."""


class ZipTooLarge(IngestError):
    pass


class ZipTooManyEntries(IngestError):
    pass


class UnsafeArchive(IngestError):
    pass


class InvalidArchive(IngestError):
    pass
