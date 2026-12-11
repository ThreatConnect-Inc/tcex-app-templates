"""Class for /api/support/info endpoint"""

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import falcon
from pydantic import Field, field_validator
from spectree import Response

from core.api.endpoint.tcvf.endpoint_base import EndpointBase
from core.api.spec import spec, tag_util
from core.api.validation.models.query_param_model import QueryParamModel, param_to_list

# separator between a root and its sub directories in a `disk_space` value (e.g. out.json_db)
PATH_SEPARATOR = '.'
ALL_ROOTS = '*'
# max files listed per path when `files` is true (largest first)
MAX_FILES = 100


class SupportInfoQueryModel(QueryParamModel):
    """Query params model for the support info endpoint."""

    disk_space: list[str] | None = Field(
        None,
        description=(
            'Comma separated list of dot paths to report disk space for: `*` (one total per '
            'root), a root (`out`), or a sub directory (`out.json_db`).'
        ),
    )
    files: bool = Field(
        False,
        description=(
            f'Also list the files directly inside each requested dot path (largest {MAX_FILES}).'
        ),
    )

    @field_validator('disk_space', mode='before')
    @classmethod
    def validate_disk_space(cls, values: str | list[str] | None) -> list[str] | None:
        """Split, strip, and de-dupe the requested dot paths."""
        if values is None:
            return None

        paths = []
        for value in param_to_list(values):
            path = value.strip()
            if path and path not in paths:
                paths.append(path)
        return paths


class SupportInfoResource(EndpointBase):
    """Class for /api/support/info endpoint

    Returns extra app info. Each piece of info is only computed when its query param is
    sent, so expensive info costs nothing unless asked for. OPTIONS lists the params.
    """

    @property
    def _roots(self) -> dict[str, Path]:
        """Return the root name to directory map that `disk_space` paths start from."""
        return {
            'out': Path(self.settings.base_path),
            'log': Path(self.tcex.inputs.model.tc_log_path),
            'temp': Path(self.tcex.inputs.model.tc_temp_path),
        }

    @staticmethod
    def _iso(timestamp: float | None) -> str | None:
        """Return an epoch timestamp as an ISO 8601 UTC string."""
        if timestamp is None:
            return None
        return datetime.fromtimestamp(timestamp, tz=UTC).isoformat()

    @staticmethod
    def _dir_stats(path: Path) -> dict[str, Any]:
        """Return total bytes, file count, and newest file mtime under path.

        Sizes are apparent size (st_size) and symlinks are not followed. Files are stat'd
        one at a time because pipeline tasks and the cleaner move and delete files while
        this runs.
        """
        total_bytes = 0
        file_count = 0
        newest = None
        for root, _dirs, names in os.walk(path):
            for name in names:
                try:
                    stat = (Path(root) / name).lstat()
                except (FileNotFoundError, PermissionError):
                    continue
                total_bytes += stat.st_size
                file_count += 1
                newest = max(newest or stat.st_mtime, stat.st_mtime)
        return {'bytes': total_bytes, 'file_count': file_count, 'newest_mtime': newest}

    def _resolve(self, dot_path: str) -> Path:
        """Return the directory a dot path points at, or raise a 400/404."""
        roots = self._roots
        root_name, *sub_dirs = dot_path.split(PATH_SEPARATOR)

        if root_name not in roots or not all(sub_dirs):
            raise falcon.HTTPBadRequest(
                title='Bad Request',
                description=(
                    f'Invalid disk_space path "{dot_path}". '
                    f'Use {ALL_ROOTS}, or a root ({", ".join(roots)}) optionally followed by '
                    f'sub directories, e.g. out{PATH_SEPARATOR}json_db.'
                ),
            )

        root = roots[root_name].resolve()
        path = root.joinpath(*sub_dirs).resolve()
        if not path.is_relative_to(root) or not path.is_dir():
            raise falcon.HTTPNotFound(
                title='Not Found', description=f'Directory "{dot_path}" not found.'
            )
        return path

    def _describe(self, path: Path, *, list_files: bool) -> dict[str, Any]:
        """Return stats for path, its immediate sub directories, and optionally its files."""
        dirs = []
        files = []
        for entry in os.scandir(path):
            try:
                if entry.is_dir(follow_symlinks=False):
                    dirs.append({'name': entry.name, **self._dir_stats(Path(entry.path))})
                elif entry.is_file(follow_symlinks=False):
                    stat = entry.stat(follow_symlinks=False)
                    files.append(
                        {'name': entry.name, 'bytes': stat.st_size, 'newest_mtime': stat.st_mtime}
                    )
            except (FileNotFoundError, PermissionError):
                continue

        dirs.sort(key=lambda d: d['bytes'], reverse=True)
        files.sort(key=lambda f: f['bytes'], reverse=True)

        described = {
            'bytes': sum(item['bytes'] for item in dirs + files),
            'file_count': sum(d['file_count'] for d in dirs) + len(files),
            'newest_mtime': max(
                (i['newest_mtime'] for i in dirs + files if i['newest_mtime']), default=None
            ),
            'dirs': dirs,
        }
        if list_files:
            described['files'] = files[:MAX_FILES]
            described['files_truncated'] = len(files) > MAX_FILES

        return self._format_times(described)

    def _format_times(self, value: Any) -> Any:
        """Convert every `newest_mtime` epoch in a result to an ISO string."""
        if isinstance(value, dict):
            return {
                k: self._iso(v) if k == 'newest_mtime' else self._format_times(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._format_times(v) for v in value]
        return value

    def _disk_space(self, dot_paths: list[str], *, list_files: bool) -> dict[str, Any]:
        """Return disk space for each requested dot path."""
        result = {}
        for dot_path in dot_paths:
            if dot_path == ALL_ROOTS:
                for name, root in self._roots.items():
                    if root.is_dir():
                        result[name] = self._format_times(self._dir_stats(root))
                continue

            result[dot_path] = self._describe(self._resolve(dot_path), list_files=list_files)
        return result

    def on_options(self, _req: falcon.Request, resp: falcon.Response):
        """Handle OPTIONS requests - describe the query params and valid disk space roots.

        Example output::

            {
                'methods': ['GET', 'OPTIONS'],
                'params': {
                    'disk_space': 'Comma separated dot paths: * (one total per root), ...',
                    'files': 'Also list the files directly inside each requested dot path.',
                },
                'disk_space_roots': ['out', 'log', 'temp'],
            }
        """
        # inherited base params (e.g. by_alias) don't apply to this endpoint
        fields = {
            name: field
            for name, field in SupportInfoQueryModel.model_fields.items()
            if name not in QueryParamModel.model_fields
        }
        resp.media = {
            'methods': ['GET', 'OPTIONS'],
            'params': {name: field.description for name, field in fields.items()},
            'disk_space_roots': list(self._roots),
        }
        resp.status = falcon.HTTP_200

    @spec.validate(
        query=SupportInfoQueryModel,
        resp=Response('HTTP_200'),
        skip_validation=True,
        tags=[tag_util],
    )
    def on_get(
        self,
        _req: falcon.Request,
        resp: falcon.Response,
        query_params: SupportInfoQueryModel,
    ):
        """Handle GET requests - return the app name and version plus any requested info.

        Example output (`?disk_space=out&files=true`)::

            {
                'app': 'Vendor Feed',
                'version': '1.0.0',
                'disk_space': {
                    'out': {
                        'bytes': 1048686,
                        'file_count': 13,
                        'newest_mtime': '2026-10-26T14:03:11+00:00',
                        'dirs': [
                            {
                                'name': 'json_db',
                                'bytes': 1048576,
                                'file_count': 12,
                                'newest_mtime': '2026-10-26T14:03:11+00:00',
                            },
                        ],
                        'files': [
                            {
                                'name': 'state.json',
                                'bytes': 110,
                                'newest_mtime': '2026-10-26T13:59:02+00:00',
                            },
                        ],
                        'files_truncated': False,
                    },
                },
            }
        """
        ij_model = self.tcex.app.ij.model
        media: dict[str, Any] = {
            'app': str(ij_model.display_name),
            'version': str(ij_model.program_version),
        }

        if query_params.disk_space:
            media['disk_space'] = self._disk_space(
                query_params.disk_space, list_files=query_params.files
            )

        resp.media = media
        resp.status = falcon.HTTP_200
