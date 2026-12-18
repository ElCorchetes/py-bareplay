"""
MFi authentication selection (DiPlay 0.2.12, #194).

Authentication selection supports the configured Local or external (USB-CH341
style / remote coprocessor) path without silently overriding it:

- Local runtime credential files can never silently override a remote
  selection, even when they exist on disk.
- An explicitly selected local path that fails is an error — never a silent
  fallback to a synthetic identity.
- Auto mode may fall back to the synthetic identity, but only with a notice.
"""

from enum import Enum
from typing import Callable, Optional, Tuple


class MfiAuthSelection(Enum):
    AUTO = "auto"
    LOCAL = "local"
    REMOTE = "remote"


class MfiSelectionError(RuntimeError):
    """The explicitly selected authentication path could not be provided."""


def select_mfi_authenticator(
    selection: "MfiAuthSelection",
    local_dir: Optional[str] = None,
    remote_url: Optional[str] = None,
    local_loader: Optional[Callable[[str], object]] = None,
    remote_factory: Optional[Callable[[str], object]] = None,
    synthetic_factory: Optional[Callable[[], object]] = None,
    log: Callable[[str], None] = print,
) -> Tuple[object, str]:
    """Returns (authenticator, note) for the configured selection."""
    selection = MfiAuthSelection(selection)

    if selection is MfiAuthSelection.REMOTE:
        if not remote_url:
            raise MfiSelectionError("Autenticación externa seleccionada sin URL de servidor MFi")
        if remote_factory is None:
            raise MfiSelectionError("Sin proveedor de autenticación externa")
        # Local runtime files never override the external selection.
        return remote_factory(remote_url), f"Autenticación externa (USB-CH341/remota): {remote_url}"

    if selection is MfiAuthSelection.LOCAL:
        if not local_dir:
            raise MfiSelectionError("Autenticación local seleccionada sin directorio de credenciales")
        if local_loader is None:
            raise MfiSelectionError("Sin cargador de credenciales locales")
        try:
            authenticator = local_loader(local_dir)
        except Exception as e:
            # Explicit local selection: never silently overridden by a
            # synthetic identity.
            raise MfiSelectionError(f"No se pudieron cargar las credenciales locales de {local_dir}: {e}") from e
        return authenticator, f"Autenticación local MFi: {local_dir}"

    # AUTO: local runtime files when they load, synthetic otherwise (with notice).
    if local_dir and local_loader is not None:
        try:
            authenticator = local_loader(local_dir)
            return authenticator, f"Autenticación local MFi: {local_dir}"
        except Exception as e:
            log(f"[MFi] Aviso cargando {local_dir}: {e}. Usando identidad sintética.")
    else:
        log("[MFi] Sin credenciales locales. Usando identidad sintética P-256.")
    if synthetic_factory is None:
        raise MfiSelectionError("Sin generador de identidad sintética")
    return synthetic_factory(), "Identidad MFi sintética (modo demostración)"
