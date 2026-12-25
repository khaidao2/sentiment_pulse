"""Image store port: keep our own copy of an image and say where it is."""

from abc import ABC, abstractmethod


class IImageStore(ABC):
    @abstractmethod
    def archive(self, url: str, name: str) -> str | None:
        """Copy the image at `url` under `name`. Returns its s3:// URI, or None if it failed."""
