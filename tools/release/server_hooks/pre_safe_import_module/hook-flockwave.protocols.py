import pkgutil


def pre_safe_import_module(api):
    # Same namespace-package fix as hook-flockwave.py, for flockwave.protocols.
    for path in pkgutil.extend_path([], api.module_name):
        api.append_package_path(path)
