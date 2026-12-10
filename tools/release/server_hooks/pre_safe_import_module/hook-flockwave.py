import pkgutil


def pre_safe_import_module(api):
    # "flockwave" is a namespace package split over several distributions
    # (server in src/, spec/protocols/... in site-packages); PyInstaller does
    # not discover all its folders on its own.
    for path in pkgutil.extend_path([], api.module_name):
        api.append_package_path(path)
