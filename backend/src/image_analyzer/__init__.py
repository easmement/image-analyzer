from importlib.metadata import version

__version__ = version("image-analyzer")


def main() -> None:
    from pathlib import Path

    import uvicorn

    from image_analyzer.core.config import settings

    # Watch only our own source. The default (the working directory) includes .venv, where
    # Windows reports spurious changes that restart the server while it's starting up.
    uvicorn.run("image_analyzer.main:app", host=settings.host, port=settings.port, reload=True,
                reload_dirs=[str(Path(__file__).parent)])
