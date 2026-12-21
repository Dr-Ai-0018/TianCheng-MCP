"""Deployment-owned image budgets and immutable per-request snapshots."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace

from .image_io import ImageLimits


def positive(value, name: str, *, integer: bool = True):
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not 0 < value < float('inf') or integer and not isinstance(value, int)):
        raise ValueError(f'{name} must be a positive finite {"integer" if integer else "number"}')
    return value


@dataclass(frozen=True)
class ImageBudget:
    defaults: ImageLimits = field(default_factory=ImageLimits)
    maximum: ImageLimits = field(default_factory=lambda: ImageLimits(
        source_bytes=128 * 1024 * 1024, pixels=96_000_000, preview_bytes=4 * 1024 * 1024,
        original_bytes=16 * 1024 * 1024, edge=4096, seconds=120))
    response_bytes: int = 24 * 1024 * 1024
    cache_bytes: int = 64 * 1024 * 1024
    cache_items: int = 64
    result_ttl_seconds: int = 900

    def __post_init__(self):
        for name in ('response_bytes', 'cache_bytes', 'cache_items', 'result_ttl_seconds'):
            positive(getattr(self, name), name)
        for name, value in self.values(self.defaults).items():
            if value > getattr(self.maximum, name):
                raise ValueError(f'Image default exceeds deployment maximum: {name}')
        for name in ('preview_bytes', 'original_bytes'):
            # Reserve bounded protocol/metadata overhead in addition to base64.
            required = 4 * ((getattr(self.maximum, name) + 2) // 3) + 16384
            if required > min(self.response_bytes, self.cache_bytes):
                raise ValueError(f'Image {name} cannot fit deployment response/cache budget')

    @staticmethod
    def values(limits):
        return {key: value for key, value in asdict(limits).items() if key != 'json_bytes'}

    @classmethod
    def parse(cls, document=None):
        document = {} if document is None else document
        allowed = {'defaults', 'maximum', 'response_bytes', 'cache_bytes', 'cache_items', 'result_ttl_seconds'}
        if not isinstance(document, dict) or set(document) - allowed:
            raise ValueError('Invalid image budget fields')
        base = cls()
        values = {}
        for key in ('defaults', 'maximum'):
            settings = document.get(key, {})
            if not isinstance(settings, dict) or set(settings) - set(cls.values(base.defaults)):
                raise ValueError(f'Invalid image {key} fields')
            values[key] = replace(getattr(base, key), **settings)
        return cls(**values, **{k: v for k, v in document.items() if k not in values})

    def document(self):
        return {'defaults': self.values(self.defaults), 'maximum': self.values(self.maximum),
                **{name: getattr(self, name) for name in
                   ('response_bytes', 'cache_bytes', 'cache_items', 'result_ttl_seconds')}}

    def resolve(self, mode='preview', *, timeout_seconds=None, max_source_bytes=None,
                max_pixels=None, max_output_bytes=None, max_edge=None):
        if mode not in ('preview', 'original', 'metadata'):
            raise ValueError('Image mode must be preview, original or metadata')
        if max_edge is not None and mode != 'preview':
            raise ValueError('max_edge is only applicable to preview')
        if max_output_bytes is not None and mode == 'metadata':
            raise ValueError('max_output_bytes is not applicable to metadata')
        overrides = {'seconds': timeout_seconds, 'source_bytes': max_source_bytes,
                     'pixels': max_pixels, 'edge': max_edge,
                     'original_bytes' if mode == 'original' else 'preview_bytes': max_output_bytes}
        effective = replace(self.defaults, json_bytes=self.response_bytes,
                            **{key: value for key, value in overrides.items() if value is not None})
        for name, value in self.values(effective).items():
            if value > getattr(self.maximum, name):
                raise ValueError(f'Image budget exceeds deployment maximum: {name}')
        return effective
