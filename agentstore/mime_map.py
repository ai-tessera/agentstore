"""Extension → MIME type and renderable flags (for artifact download and inline display)"""

# Text types → text/*, CLI can inline print, browser can render with syntax highlighting
TEXT_EXT = frozenset(
    {
        "txt",
        "log",
        "md",
        "markdown",
        "html",
        "htm",
        "yaml",
        "yml",
        "json",
        "csv",
        "svg",
        "py",
        "ts",
        "js",
        "go",
        "rs",
        "c",
        "cpp",
        "h",
        "sh",
        "css",
        "xml",
        "java",
    }
)

# Image types -> image/*, support inline display
IMAGE_EXT = frozenset({"png", "jpg", "jpeg", "gif", "webp", "bmp", "ico"})

# Document types -> application/* but CLI recognizable (for download extension matching)
OFFICE_EXT = frozenset({"pdf", "pptx", "docx", "xlsx"})

# All recognizable extensions (rest -> application/octet-stream)
ALL_KNOWN = TEXT_EXT | IMAGE_EXT | OFFICE_EXT

_MIME = {
    "txt": "text/plain",
    "log": "text/plain",
    "md": "text/markdown",
    "markdown": "text/markdown",
    "html": "text/html",
    "htm": "text/html",
    "yaml": "text/yaml",
    "yml": "text/yaml",
    "json": "application/json",
    "csv": "text/csv",
    "svg": "image/svg+xml",
    "py": "text/x-python",
    "ts": "text/x-typescript",
    "js": "text/javascript",
    "go": "text/x-go",
    "rs": "text/x-rust",
    "c": "text/x-c",
    "cpp": "text/x-c++src",
    "h": "text/x-c",
    "sh": "text/x-sh",
    "css": "text/css",
    "xml": "application/xml",
    "java": "text/x-java",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "bmp": "image/bmp",
    "ico": "image/x-icon",
    "pdf": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def mime_type(ext: str) -> str:
    """Return MIME type for extension; unknown returns application/octet-stream"""
    return _MIME.get(ext.lower().lstrip("."), "application/octet-stream")


def is_text(ext: str) -> bool:
    """Is extension a text type (CLI can inline-print)"""
    return ext.lower().lstrip(".") in TEXT_EXT


def is_image(ext: str) -> bool:
    """Is extension an image type"""
    return ext.lower().lstrip(".") in IMAGE_EXT
