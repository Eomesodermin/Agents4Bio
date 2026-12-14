"""Stage-1 strict Python AST hygiene linter for contributor adapters.

NOTE: Static AST linting is syntax/hygiene checking ONLY and is NEVER a security
boundary; it cannot be complete against dynamic Python dispatch. OS/userns/container
isolation (Apptainer ``--containall --network=none`` and subprocess rlimits from KAN-60)
enforces containment. Untrusted contributor adapters MUST always run inside the
sandboxed container, never bare on a host/login node.

Hygiene scope:
- Blocks obvious network modules/calls (``socket``, ``urllib``, ``requests``, ``http``),
  process execution (``subprocess``, ``os.system``, ``pty``), dynamic ``eval``/``exec``/
  ``ctypes``/reflection, and file writes outside the adapter return contract.
- Allows baseline safe stdlib/numeric/SDK imports and reviewed container libraries
  (aligned with ``hpc/a4b_sandbox.def`` and ``requirements/ci-datasets-lock.txt``) when
  explicitly declared in ``manifest.yaml`` ``tools_used``.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
import re
import string
import sys
from typing import Any, NamedTuple

from a4b._common import read_regular_file
from a4b.data_fetch import UnsafeZipMemberError, validate_safe_relative_name
from a4b.yaml_bounds import strict_bounded_load

SAFE_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*$")
PEP440_PINNED_VERSION_RE = re.compile(
    r"^(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|alpha|b|beta|c|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?(?:\+[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)?$"
)
_PEP503_NORM_RE = re.compile(r"[-_.]+")

# Reviewed container libraries aligned with hpc/a4b_sandbox.def and requirements/ci-datasets-lock.txt.
# Keys are PEP 503-normalized package names; values are their top-level Python import names.
REVIEWED_LIBRARIES: dict[str, str] = {
    "anndata": "anndata",
    "h5py": "h5py",
    "natsort": "natsort",
    "numpy": "numpy",
    "openpyxl": "openpyxl",
    "pandas": "pandas",
    "pyarrow": "pyarrow",
    "pydeseq2": "pydeseq2",
    "scikit-learn": "sklearn",
    "scipy": "scipy",
    "statsmodels": "statsmodels",
    "zarr": "zarr",
}
REVIEWED_PACKAGE_ALIASES: dict[str, str] = {
    "sklearn": "scikit-learn",
}
BASELINE_REVIEWED_PACKAGES: frozenset[str] = frozenset({"numpy", "pandas", "scipy"})
DECLARED_REQUIRED_LIBRARIES: dict[str, str] = {
    pkg: mod for pkg, mod in REVIEWED_LIBRARIES.items() if pkg not in BASELINE_REVIEWED_PACKAGES
}
IMPORT_ROOT_TO_REVIEWED_PKG: dict[str, str] = {mod: pkg for pkg, mod in REVIEWED_LIBRARIES.items()}


class DeclaredReaderSpec(NamedTuple):
    path_kw: str
    mode_kind: str | None = None
    forbidden_kws: frozenset[str] = frozenset()
    forbidden_pos_args: tuple[tuple[int, str], ...] = ()
    max_pos_args: int | None = None


DECLARED_READER_SPECS: dict[str, DeclaredReaderSpec] = {
    "openpyxl.load_workbook": DeclaredReaderSpec("filename"),
    "anndata.read": DeclaredReaderSpec("filename", mode_kind="backed_ro"),
    "anndata.read_h5ad": DeclaredReaderSpec("filename", mode_kind="backed_ro"),
    "anndata.read_zarr": DeclaredReaderSpec("store"),
    "anndata.read_mtx": DeclaredReaderSpec("filename"),
    "anndata.read_hdf": DeclaredReaderSpec("filename"),
    "anndata.read_csv": DeclaredReaderSpec("filename"),
    "anndata.read_tsv": DeclaredReaderSpec("filename"),
    "anndata.read_excel": DeclaredReaderSpec("filename"),
    "anndata.read_loom": DeclaredReaderSpec("filename"),
    "anndata.read_text": DeclaredReaderSpec("filename"),
    "anndata.read_umi_tools": DeclaredReaderSpec("filename"),
    "anndata.io.read": DeclaredReaderSpec("filename", mode_kind="backed_ro"),
    "anndata.io.read_h5ad": DeclaredReaderSpec("filename", mode_kind="backed_ro"),
    "anndata.io.read_zarr": DeclaredReaderSpec("store"),
    "anndata.io.read_mtx": DeclaredReaderSpec("filename"),
    "anndata.io.read_hdf": DeclaredReaderSpec("filename"),
    "anndata.io.read_csv": DeclaredReaderSpec("filename"),
    "anndata.io.read_tsv": DeclaredReaderSpec("filename"),
    "anndata.io.read_excel": DeclaredReaderSpec("filename"),
    "anndata.io.read_loom": DeclaredReaderSpec("filename"),
    "anndata.io.read_text": DeclaredReaderSpec("filename"),
    "anndata.io.read_umi_tools": DeclaredReaderSpec("filename"),
    "pyarrow.parquet.read_table": DeclaredReaderSpec("source", forbidden_kws=frozenset({"filesystem"}), max_pos_args=1),
    "pyarrow.parquet.ParquetFile": DeclaredReaderSpec("source", forbidden_kws=frozenset({"filesystem"}), max_pos_args=1),
    "pyarrow.parquet.read_metadata": DeclaredReaderSpec(
        "where", forbidden_kws=frozenset({"filesystem"}), forbidden_pos_args=((3, "filesystem"),)
    ),
    "pyarrow.parquet.read_schema": DeclaredReaderSpec(
        "where", forbidden_kws=frozenset({"filesystem"}), forbidden_pos_args=((3, "filesystem"),)
    ),
    "pyarrow.feather.read_table": DeclaredReaderSpec("source"),
    "pyarrow.csv.read_csv": DeclaredReaderSpec("input_file"),
    "pyarrow.json.read_json": DeclaredReaderSpec("input_file"),
    "pyarrow.ipc.open_file": DeclaredReaderSpec("source"),
    "pyarrow.ipc.open_stream": DeclaredReaderSpec("source"),
    "pyarrow.ipc.RecordBatchFileReader": DeclaredReaderSpec("source"),
    "pyarrow.ipc.RecordBatchStreamReader": DeclaredReaderSpec("source"),
    "h5py.File": DeclaredReaderSpec(
        "name", mode_kind="optional_r", forbidden_kws=frozenset({"driver"}), forbidden_pos_args=((2, "driver"),)
    ),
    "zarr.open": DeclaredReaderSpec("store", mode_kind="required_r"),
    "zarr.open_group": DeclaredReaderSpec("store", mode_kind="required_r"),
    "zarr.open_array": DeclaredReaderSpec("store", mode_kind="required_r"),
    "zarr.load": DeclaredReaderSpec("store"),
}

_ANNDATA_READER_EXPORTS = frozenset({
    "read", "read_h5ad", "read_zarr", "read_mtx", "read_hdf",
    "read_csv", "read_tsv", "read_excel", "read_loom", "read_text", "read_umi_tools",
})
_OPENPYXL_UTIL_EXPORTS = frozenset({
    "get_column_letter", "column_index_from_string", "coordinate_to_tuple",
    "range_boundaries", "rows_from_range", "cols_from_range",
    "quote_sheetname", "absolute_coordinate",
})
_STATSMODELS_STATS_EXPORTS = frozenset({
    "multipletests", "fdrcorrection", "fdrcorrection_twostage", "local_fdr",
    "proportion_confint", "proportions_ztest", "binom_test",
    "Table2x2", "mcnemar", "cochrans_q",
    "ttest_ind", "ztest", "DescrStatsW", "CompareMeans",
})

# Strict per-library allowlist of submodules and non-module exports for declared tools_used libraries.
DECLARED_ALLOWED_MODULES: dict[str, frozenset[str]] = {
    "openpyxl": frozenset({"load_workbook"}),
    "openpyxl.utils": _OPENPYXL_UTIL_EXPORTS,
    "openpyxl.utils.cell": _OPENPYXL_UTIL_EXPORTS,
    "anndata": _ANNDATA_READER_EXPORTS | frozenset({"concat"}),
    "anndata.io": _ANNDATA_READER_EXPORTS,
    "pyarrow": frozenset({"Table", "RecordBatch", "Schema", "Field", "schema", "field", "array"}),
    "pyarrow.parquet": frozenset({"read_table", "read_metadata", "read_schema", "ParquetFile"}),
    "pyarrow.feather": frozenset({"read_table"}),
    "pyarrow.csv": frozenset({"read_csv", "ReadOptions", "ParseOptions", "ConvertOptions"}),
    "pyarrow.ipc": frozenset({"open_file", "open_stream", "RecordBatchFileReader", "RecordBatchStreamReader"}),
    "pyarrow.json": frozenset({"read_json", "ReadOptions", "ParseOptions"}),
    "h5py": frozenset({"File", "Group", "Dataset", "Datatype"}),
    "zarr": frozenset({"open", "open_group", "open_array", "load", "Group", "Array"}),
    "natsort": frozenset({
        "natsorted", "realsorted", "humansorted", "index_natsorted",
        "index_realsorted", "index_humansorted", "order_by_index",
        "ns", "natsort_keygen", "natsort_key",
    }),
    "pydeseq2": frozenset(),
    "pydeseq2.preprocessing": frozenset({"deseq2_norm", "deseq2_norm_fit", "deseq2_norm_transform"}),
    "sklearn": frozenset(),
    "sklearn.decomposition": frozenset({"PCA", "TruncatedSVD", "NMF", "FastICA", "FactorAnalysis", "IncrementalPCA"}),
    "sklearn.preprocessing": frozenset({
        "StandardScaler", "MinMaxScaler", "RobustScaler", "MaxAbsScaler", "Normalizer",
        "QuantileTransformer", "PowerTransformer", "LabelEncoder", "OneHotEncoder",
        "OrdinalEncoder", "PolynomialFeatures", "Binarizer",
    }),
    "sklearn.impute": frozenset({"SimpleImputer", "KNNImputer"}),
    "sklearn.manifold": frozenset({"TSNE", "MDS", "Isomap", "SpectralEmbedding"}),
    "sklearn.cluster": frozenset({"KMeans", "MiniBatchKMeans", "AgglomerativeClustering", "DBSCAN", "SpectralClustering"}),
    "sklearn.metrics": frozenset({
        "pairwise_distances", "silhouette_score", "roc_auc_score", "roc_curve",
        "precision_recall_curve", "auc", "accuracy_score", "f1_score",
        "r2_score", "mean_squared_error", "mean_absolute_error", "confusion_matrix",
    }),
    "sklearn.linear_model": frozenset({"LinearRegression", "Ridge", "Lasso", "LogisticRegression", "ElasticNet"}),
    "sklearn.model_selection": frozenset({"KFold", "StratifiedKFold", "train_test_split", "cross_val_score"}),
    "sklearn.feature_selection": frozenset({"VarianceThreshold", "SelectKBest"}),
    "sklearn.neighbors": frozenset({"NearestNeighbors", "KNeighborsClassifier", "KNeighborsRegressor"}),
    "sklearn.mixture": frozenset({"GaussianMixture"}),
    "sklearn.cross_decomposition": frozenset({"CCA", "PLSRegression"}),
    "statsmodels": frozenset(),
    "statsmodels.api": frozenset({
        "OLS", "WLS", "GLS", "GLSAR", "RLM", "QuantReg", "GLM",
        "Logit", "Probit", "MNLogit", "Poisson", "NegativeBinomial",
        "MixedLM", "GEE", "PHReg", "SurvfuncRight", "add_constant", "cov_struct",
    }),
    "statsmodels.stats": _STATSMODELS_STATS_EXPORTS,
    "statsmodels.stats.multitest": frozenset({"multipletests", "fdrcorrection", "fdrcorrection_twostage", "local_fdr"}),
    "statsmodels.stats.proportion": frozenset({"proportion_confint", "proportions_ztest", "binom_test"}),
    "statsmodels.stats.contingency_tables": frozenset({"Table2x2", "mcnemar", "cochrans_q"}),
    "statsmodels.stats.weightstats": frozenset({"ttest_ind", "ztest", "DescrStatsW", "CompareMeans"}),
    "statsmodels.regression": frozenset(),
    "statsmodels.regression.linear_model": frozenset({"OLS", "WLS", "GLS", "GLSAR"}),
    "statsmodels.genmod": frozenset(),
    "statsmodels.genmod.generalized_linear_model": frozenset({"GLM"}),
    "statsmodels.genmod.families": frozenset({"Gaussian", "Binomial", "Poisson", "NegativeBinomial", "Gamma", "InverseGaussian", "Tweedie"}),
    "statsmodels.discrete": frozenset(),
    "statsmodels.discrete.discrete_model": frozenset({"Logit", "Probit", "MNLogit", "Poisson", "NegativeBinomial"}),
    "statsmodels.robust": frozenset(),
    "statsmodels.robust.robust_linear_model": frozenset({"RLM"}),
    "statsmodels.duration": frozenset(),
    "statsmodels.duration.hazard_regression": frozenset({"PHReg"}),
    "statsmodels.duration.survfunc": frozenset({"SurvfuncRight"}),
}

DECLARED_SUBMODULE_TRANSITIONS: dict[tuple[str, str], str] = {
    **{
        (mod_path.rsplit(".", 1)[0], mod_path.rsplit(".", 1)[1]): mod_path
        for mod_path in DECLARED_ALLOWED_MODULES
        if "." in mod_path
    },
    ("statsmodels.api", "stats"): "statsmodels.stats",
    ("statsmodels.api", "families"): "statsmodels.genmod.families",
    ("statsmodels.api", "robust"): "statsmodels.robust",
}

ALLOWED_IMPORTS = {
    "math",
    "json",
    "re",
    "numpy",
    "numpy.linalg",
    "numpy.fft",
    "numpy.random",
    "numpy.ma",
    "scipy",
    "scipy.stats",
    "scipy.sparse",
    "scipy.linalg",
    "scipy.spatial",
    "scipy.signal",
    "scipy.special",
    "scipy.optimize",
    "scipy.interpolate",
    "pandas",
    "pandas.api",
    "pandas.api.types",
    "a4b",
    "a4b.sdk",
}
ALLOWED_TOP_IMPORTS = {mod.split(".")[0] for mod in ALLOWED_IMPORTS}

PACKAGE_ALLOWED_SUBMODULES = {
    "pandas.api": {"types"},
}

PACKAGE_DISALLOWED_SUBMODULES = {
    "numpy": {
        "ctypeslib", "f2py", "testing", "distutils", "core", "lib", "compat",
        "matlib", "matrixlib", "polynomial", "test", "dtypes", "exceptions",
        "typing", "rec", "char", "strings", "emath", "version",
    },
    "numpy.ma": {
        "core", "extras", "mrecords", "timer_comparison", "bench",
    },
    "numpy.random": {
        "bit_generator", "mtrand", "c_distributions",
    },
    "scipy": {
        "cluster", "constants", "datasets", "differentiate", "fft", "fftpack",
        "integrate", "io", "misc", "ndimage", "odr", "test",
    },
    "scipy.linalg": {
        "interpolative", "blas", "lapack", "cython_blas", "cython_lapack",
    },
    "scipy.signal": {
        "spline",
    },
    "pandas": {
        "io", "core", "compat", "util", "testing", "plotting", "tseries",
        "offsets", "arrays", "errors", "test",
    },
    "pandas.api": {
        "typing", "extensions", "indexers", "interchange",
    },
    "json": {
        "decoder", "encoder", "scanner",
    },
}

ALLOWED_SDK_EXPORTS = {
    "read_tsv",
    "read_csv",
    "read_excel",
    "read_10x_mtx_pseudobulk",
    "read_10x_h5_pseudobulk",
    "read_10x_mtx_sparse",
    "read_10x_h5_sparse",
    "estimate_10x_memory_mb",
    "coerce_numeric",
    "map_features",
    "pseudobulk",
    "expand_survival_event_table",
    "survival_matrix",
}

FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "input",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "dir",
    "getattr",
    "setattr",
    "delattr",
    "hasattr",
    "type",
    "object",
    "super",
    "memoryview",
    "classmethod",
    "staticmethod",
    "property",
}
FORBIDDEN_NAMES = FORBIDDEN_CALLS | {
    "__builtins__",
    "__loader__",
    "__spec__",
    "__package__",
    "__cached__",
    "__file__",
    "__doc__",
    "__annotations__",
    "__name__",
}

FORBIDDEN_STDLIB_MODULES = {
    "os", "sys", "builtins", "inspect", "operator", "importlib", "ctypes",
    "subprocess", "pathlib", "shutil", "io", "pickle", "marshal", "gc",
    "traceback", "warnings", "dataclasses", "sysconfig", "pkgutil", "runpy",
    "code", "codeop", "compileall", "dis", "ast", "tokenize", "token",
    "linecache", "pickletools", "cPickle", "posix", "nt", "posixpath",
    "ntpath", "genericpath", "stat", "st", "bdb", "pdb", "faulthandler",
    "resource", "signal", "mmap", "fcntl", "pty", "termios", "tty",
    "threading", "multiprocessing", "concurrent", "venv", "ensurepip", "site",
    "codecs", "functools", "copyreg", "enum", "contextlib", "weakref", "abc",
    "itertools", "collections", "argparse", "fileinput", "platform", "pprint",
    "textwrap", "unicodedata", "uuid", "tempfile", "glob", "fnmatch",
    "sqlite3", "socket", "ssl", "http", "urllib", "requests", "httpx", "aiohttp", "urllib3", "ftplib", "bz2", "lzma",
    "gzip", "tarfile", "zipfile", "csv", "charset_normalizer", "pytz",
    "zoneinfo", "numexpr", "pyarrow", "typing", "decimal", "numbers", "struct",
    "datetime",
    "jinja2",
    "matplotlib",
    # Internal module aliases exposed by numpy/pandas
    "pkl", "pa", "pc", "ne",
}
FORBIDDEN_SUBMODULE_ATTRS = {
    "np", "pd", "numpy", "pandas", "scipy",
    "ctypeslib", "f2py", "testing", "distutils", "core", "lib", "compat",
    "matlib", "matrixlib", "defmatrix", "polynomial", "test", "exceptions",
    "rec", "char", "strings", "emath",
    "cluster", "constants", "datasets", "differentiate", "fftpack",
    "integrate", "misc", "ndimage", "odr",
    "util", "plotting", "tseries", "offsets", "arrays", "errors",
    "extras", "mrecords", "timer_comparison", "bench",
    "bit_generator", "mtrand", "c_distributions",
    "interpolative", "blas", "lapack", "cython_blas", "cython_lapack", "spline",
    "extensions", "indexers", "interchange", "decoder", "encoder", "scanner",
}
FORBIDDEN_MODULE_ATTRS = FORBIDDEN_STDLIB_MODULES | FORBIDDEN_SUBMODULE_ATTRS

ALLOWED_TO_ATTRS = frozenset({"to_numpy", "to_list", "to_frame", "to_dict", "to_series", "to_df", "to_pandas"})
FORBIDDEN_IO_ATTR_PREFIXES = ("read_", "to_", "from_", "load", "save", "write_")
FORBIDDEN_IO_ATTR_EXACT = {
    "open", "memmap", "genfromtxt", "loadtxt", "fromfile", "frombuffer", "fromregex",
    "DataSource", "dump", "dumps", "tofile", "load", "loads",
    "save", "savetxt", "savez", "savez_compressed",
    "system", "popen", "spawn", "fork", "Path", "eval", "query",
    "read", "write", "writelines",
    "ExcelFile", "ExcelWriter", "HDFStore", "TextFileReader", "get_handle",
    "from_formula", "formula",
    "StataReader", "JsonReader", "SASReader", "XportReader", "SAS7BDATReader",
    "mmread", "mmwrite", "mminfo", "readsav", "netcdf_file", "wavfile",
    "hb_read", "hb_write", "FortranFile", "whosmat", "arff",
    "attrgetter", "methodcaller", "itemgetter",
    "ctypes", "ctypeslib", "f2py", "distutils", "testing", "LowLevelCallable",
    "io", "datasets", "misc", "lib", "core", "compat", "util",
    "codecs", "functools", "copyreg", "enum",
    "show_config", "show_runtime", "show_versions", "format_map",
    "style", "Styler", "env", "environment", "environment_class",
    "template_class", "template_html", "template_html_style",
    "template_html_table", "template_latex", "template_string",
    "compile_expression", "compile_templates", "render", "overlay",
    "jinja2",
    "matplotlib", "plot", "hist", "boxplot", "PlotAccessor",
    "options", "set_option", "get_option", "reset_option",
    "describe_option", "option_context",
    "print_figure", "print_png", "print_pdf", "print_svg", "print_svgz",
    "print_eps", "print_ps", "print_pgf", "print_jpeg", "print_jpg",
    "print_tif", "print_tiff", "print_webp", "print_gif", "print_avif",
    "print_raw", "print_rgba", "FontProperties", "set_file",
    "unlink", "mkdir", "rmdir", "touch", "symlink_to", "hardlink_to", "chmod", "joinpath", "iterdir",
    "with_read_only",
    "filename", "root", "store",
}
_SAFE_LOCAL_STORE_ATTRS = frozenset({"index", "columns", "name", "names"})
_BASELINE_CONVERSION_METHODS = ALLOWED_TO_ATTRS | frozenset({"toarray", "todense"})
_DF_VIEW_ATTRS = frozenset({"obs", "var", "obs_names", "var_names"})
_SCALAR_CONVERTER_CALLS = frozenset({"str", "int", "float", "bool", "len", "repr"})
FORBIDDEN_REFLECTION_ATTR_PREFIXES = ("gi_", "cr_", "ag_")
FORBIDDEN_REFLECTION_ATTR_EXACT = {
    "f_back",
    "f_builtins",
    "f_code",
    "f_globals",
    "f_lasti",
    "f_lineno",
    "f_locals",
    "f_trace",
    "f_trace_lines",
    "f_trace_opcodes",
    "tb_frame",
    "tb_lasti",
    "tb_lineno",
    "tb_next",
}
ALLOWED_SDK_READERS = {
    "read_tsv",
    "read_csv",
    "read_excel",
    "read_10x_mtx_pseudobulk",
    "read_10x_h5_pseudobulk",
    "read_10x_mtx_sparse",
    "read_10x_h5_sparse",
}

DISPATCH_METHODS = frozenset({"apply", "agg", "aggregate", "transform", "map", "applymap", "pipe"})
ALLOWED_REDUCER_STRINGS = frozenset({
    "sum",
    "mean",
    "median",
    "min",
    "max",
    "std",
    "var",
    "count",
    "nunique",
    "size",
    "first",
    "last",
    "prod",
    "any",
    "all",
})

_FORMATTER = string.Formatter()


def _is_forbidden_identifier(name: str) -> bool:
    return name in FORBIDDEN_NAMES or name.startswith("__")


def _is_safe_literal_kwargs(expr: ast.expr) -> bool:
    """Allow `**` unpacking only for dict literals with constant string keys and no `'memory'` key."""
    if not isinstance(expr, ast.Dict):
        return False
    return all(
        isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value != "memory"
        for key in expr.keys
    )


def _is_safe_literal_format_call(call_node: ast.Call) -> bool:
    """Allow `.format(...)` only on a string literal without attribute/subscript traversal."""
    func = call_node.func
    if not isinstance(func, ast.Attribute) or func.attr != "format":
        return False
    if not isinstance(func.value, ast.Constant) or not isinstance(func.value.value, str):
        return False
    try:
        parsed = list(_FORMATTER.parse(func.value.value))
    except ValueError:
        return False
    for _, field_name, format_spec, _ in parsed:
        if field_name is not None and any(ch in field_name for ch in ".[]{}"):
            return False
        if format_spec and any(ch in format_spec for ch in "{}"):
            return False
    return True


def _bound_identifier_names(node: ast.AST) -> list[str]:
    """Return non-ast.Name identifiers bound or declared by AST statements/patterns."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return list(node.names)
    if isinstance(node, ast.ExceptHandler) and node.name:
        return [node.name]
    if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
        return [node.name]
    if isinstance(node, ast.MatchMapping) and node.rest:
        return [node.rest]
    type_param_cls = tuple(
        cls
        for cls in (
            getattr(ast, "TypeVar", None),
            getattr(ast, "ParamSpec", None),
            getattr(ast, "TypeVarTuple", None),
        )
        if cls is not None
    )
    if type_param_cls and isinstance(node, type_param_cls):
        return [node.name]
    return []


def _is_allowed_special_attr(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Allow `.types` only on `pandas.api` and `.compile` only on `re`."""
    if node.attr == "types":
        return (
            (isinstance(node.value, ast.Attribute) and node.value.attr == "api")
            or (isinstance(node.value, ast.Name) and node.value.id in package_aliases["pandas.api"])
        )
    if node.attr == "compile":
        return isinstance(node.value, ast.Name) and node.value.id in package_aliases["re"]
    return False


def _is_disallowed_pkg_attr(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Check package-specific disallowed submodules on imported package aliases."""
    if not isinstance(node.value, ast.Name):
        return False
    for pkg in ("numpy", "scipy", "pandas"):
        if node.value.id in package_aliases[pkg] and node.attr in PACKAGE_DISALLOWED_SUBMODULES.get(pkg, set()):
            return True
    return False


def _is_forbidden_attr_or_call(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Return True if an attribute access or call violates IO, module, or builtin guards."""
    attr = node.attr
    if attr.startswith(FORBIDDEN_IO_ATTR_PREFIXES) and attr not in ALLOWED_TO_ATTRS:
        return True
    if attr in FORBIDDEN_IO_ATTR_EXACT or attr in FORBIDDEN_MODULE_ATTRS:
        return True
    if (attr in FORBIDDEN_NAMES or attr == "types") and not _is_allowed_special_attr(node, package_aliases):
        return True
    return _is_disallowed_pkg_attr(node, package_aliases)


def _attr_root_name(node: ast.Attribute) -> str | None:
    """Return the root Name id of an attribute chain, or None if not rooted at a Name."""
    cur: ast.AST = node.value
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _is_allowed_scipy_transform_attr(node: ast.Attribute, package_aliases: dict[str, set[str]]) -> bool:
    """Allow bare `scipy.spatial.transform` submodule references on un-reassigned module aliases."""
    if node.attr != "transform":
        return False
    if isinstance(node.value, ast.Name) and node.value.id in package_aliases["scipy.spatial"]:
        return True
    return (
        isinstance(node.value, ast.Attribute)
        and node.value.attr == "spatial"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id in package_aliases["scipy"]
    )


def _is_package_attr_chain(
    expr: ast.AST,
    safe_pkg_roots: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str] | None = None,
) -> bool:
    """Return True if expr is a dotted attribute chain rooted at an allowed package or sdk export."""
    if not isinstance(expr, ast.Attribute):
        return False
    cur: ast.AST = expr
    depth = 0
    while isinstance(cur, ast.Attribute):
        if mutated_attrs and cur.attr in mutated_attrs:
            return False
        depth += 1
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return False
    if cur.id in sdk_aliases:
        return depth == 1 and expr.attr in ALLOWED_SDK_EXPORTS
    return cur.id in safe_pkg_roots


def _is_safe_callable_expr(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    """Allow only lambdas, non-reassigned local defs/imports, or allowed package attribute chains."""
    if isinstance(expr, ast.Lambda):
        return True
    if isinstance(expr, ast.Name):
        return not _is_forbidden_identifier(expr.id) and expr.id in (safe_def_names | safe_import_callables)
    if isinstance(expr, ast.Attribute):
        return _is_package_attr_chain(expr, safe_pkg_roots, sdk_aliases, mutated_attrs)
    return False


def _is_safe_reducer_or_callable(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value in ALLOWED_REDUCER_STRINGS
    return _is_safe_callable_expr(expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs)


def _is_safe_reducer_list(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    return (
        isinstance(expr, ast.List)
        and bool(expr.elts)
        and all(
            not isinstance(elt, ast.Starred)
            and _is_safe_reducer_or_callable(
                elt, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
            )
            for elt in expr.elts
        )
    )


def _is_safe_dict_key(expr: ast.AST | None) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, (str, int)) and not isinstance(expr.value, bool)
    if isinstance(expr, ast.Tuple) and expr.elts:
        return all(isinstance(e, ast.Constant) and isinstance(e.value, (str, int)) and not isinstance(e.value, bool) for e in expr.elts)
    return False


def _is_safe_agg_or_apply_arg(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    if _is_safe_reducer_or_callable(
        expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
    ):
        return True
    if _is_safe_reducer_list(
        expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
    ):
        return True
    if isinstance(expr, ast.Dict) and expr.keys:
        for key, val in zip(expr.keys, expr.values):
            if not _is_safe_dict_key(key):
                return False
            if not (
                _is_safe_reducer_or_callable(
                    val, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
                )
                or _is_safe_reducer_list(
                    val, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
                )
            ):
                return False
        return True
    return False


def _is_safe_map_arg(
    expr: ast.AST,
    safe_pkg_roots: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    """Allow callable expressions, mapping Names (e.g. sdk.map_features dicts), or literal dicts on `.map()`."""
    if isinstance(expr, ast.Lambda):
        return True
    if isinstance(expr, ast.Name):
        return not _is_forbidden_identifier(expr.id)
    if isinstance(expr, ast.Dict):
        return all(key is not None for key in expr.keys)
    if isinstance(expr, ast.Attribute):
        return _is_package_attr_chain(expr, safe_pkg_roots, sdk_aliases, mutated_attrs)
    return False


def _is_safe_pipe_arg(
    expr: ast.AST,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> bool:
    if _is_safe_callable_expr(
        expr, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
    ):
        return True
    if isinstance(expr, ast.Tuple) and len(expr.elts) == 2:
        fn_node, target_kw = expr.elts
        return (
            _is_safe_callable_expr(
                fn_node, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
            )
            and isinstance(target_kw, ast.Constant)
            and isinstance(target_kw.value, str)
        )
    return False


def _check_dispatch_call(
    node: ast.Call,
    safe_def_names: set[str],
    safe_pkg_roots: set[str],
    safe_import_callables: set[str],
    sdk_aliases: set[str],
    mutated_attrs: set[str],
) -> str | None:
    """Validate callable/reducer argument for apply/agg/aggregate/transform/map/applymap/pipe."""
    assert isinstance(node.func, ast.Attribute)
    attr = node.func.attr
    if _is_package_attr_chain(node.func, safe_pkg_roots, sdk_aliases):
        return f"Line {node.lineno}: Disallowed unbound package dispatch call '.{attr}()'"
    if any(isinstance(arg, ast.Starred) for arg in node.args) or any(kw.arg is None for kw in node.keywords):
        return f"Line {node.lineno}: Disallowed starred or **kwargs unpacking in '.{attr}()'"

    kw_names = ("arg", "func") if attr == "map" else ("func",)
    func_kws = [kw for kw in node.keywords if kw.arg in kw_names]
    if len(func_kws) > 1 or (node.args and func_kws):
        return f"Line {node.lineno}: Ambiguous callable/func argument in '.{attr}()'"

    if node.args:
        target = node.args[0]
    elif func_kws:
        target = func_kws[0].value
    elif attr in {"agg", "aggregate"} and node.keywords:
        named_kws = [kw for kw in node.keywords if kw.arg != "axis"]
        if named_kws and all(
            isinstance(kw.value, ast.Tuple)
            and len(kw.value.elts) == 2
            and _is_safe_dict_key(kw.value.elts[0])
            and _is_safe_reducer_or_callable(
                kw.value.elts[1], safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
            )
            for kw in named_kws
        ):
            return None
        return f"Line {node.lineno}: Disallowed keyword aggregation in '.{attr}()'; use explicit safe reducers or callables"
    else:
        return f"Line {node.lineno}: Missing callable/func argument in '.{attr}()'"

    if attr in {"apply", "agg", "aggregate", "transform"}:
        ok = _is_safe_agg_or_apply_arg(
            target, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
        )
    elif attr == "applymap":
        ok = _is_safe_callable_expr(
            target, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
        )
    elif attr == "pipe":
        ok = _is_safe_pipe_arg(
            target, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
        )
    else:
        ok = _is_safe_map_arg(target, safe_pkg_roots, sdk_aliases, mutated_attrs)

    if not ok:
        return (
            f"Line {node.lineno}: Disallowed dynamic or string-name dispatch in '.{attr}()'; "
            "use a lambda, local def, allowed package callable, or safe literal reducer"
        )
    return None


def normalize_package_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return _PEP503_NORM_RE.sub("-", name).lower()


def resolve_reviewed_package_name(name: str) -> str:
    """Normalize a package name and map known import-name aliases to canonical reviewed names."""
    norm = normalize_package_name(name)
    return REVIEWED_PACKAGE_ALIASES.get(norm, norm)


def parse_sandbox_reviewed_libraries(def_path: Path) -> dict[str, str]:
    """Parse ``ReviewedLibraries`` pkg==version pins from ``hpc/a4b_sandbox.def`` ``%labels``."""
    text = read_regular_file(def_path, max_bytes=256 * 1024).decode("utf-8")
    if "%labels" not in text:
        raise ValueError(f"{def_path}: missing %labels section")
    labels_block = re.split(r"\n%[A-Za-z]+", text.split("%labels", 1)[1], maxsplit=1)[0]
    raw_reviewed = None
    for raw_line in labels_block.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        key, sep, value = stripped.partition(" ")
        if sep and key == "ReviewedLibraries":
            raw_reviewed = value.strip()
            break
    if not raw_reviewed:
        raise ValueError(f"{def_path}: %labels missing ReviewedLibraries")
    pins: dict[str, str] = {}
    for item in raw_reviewed.split(","):
        tok = item.strip()
        pkg, sep, ver = tok.partition("==")
        if not sep or not pkg or not ver:
            raise ValueError(f"{def_path}: invalid ReviewedLibraries pin {tok!r}")
        norm = normalize_package_name(pkg)
        if norm in pins:
            raise ValueError(f"{def_path}: duplicate ReviewedLibraries package {norm!r}")
        pins[norm] = ver
    return pins


def _resolve_tools_used(
    tools_used: Any,
    *,
    require_version: bool = True,
    prefix: str = "manifest.tools_used",
) -> tuple[set[str], list[str]]:
    """Validate and resolve declared ``tools_used`` entries against ``REVIEWED_LIBRARIES``."""
    if tools_used is None:
        return set(), []
    if not isinstance(tools_used, (list, tuple)):
        return set(), [f"INVALID_TOOLS_USED: {prefix} must be a list of {{name, version}} objects"]

    declared: set[str] = set()
    errors: list[str] = []
    for idx, entry in enumerate(tools_used):
        if isinstance(entry, str) and not require_version:
            raw_name = entry
            raw_ver: str | None = None
        elif isinstance(entry, Mapping):
            name_val = entry.get("name")
            ver_val = entry.get("version")
            if not isinstance(name_val, str) or "\n" in name_val or "\r" in name_val or not SAFE_PACKAGE_NAME_RE.fullmatch(name_val):
                errors.append(f"INVALID_TOOLS_USED: {prefix}[{idx}].name must be a non-empty safe package name, got {name_val!r}")
                continue
            if not isinstance(ver_val, str) or "\n" in ver_val or "\r" in ver_val or not PEP440_PINNED_VERSION_RE.fullmatch(ver_val):
                errors.append(
                    f"INVALID_TOOLS_USED: {prefix}[{idx}].version must be a PEP 440 pinned-style version string, got {ver_val!r}"
                )
                continue
            raw_name = name_val
            raw_ver = ver_val
        else:
            errors.append(f"INVALID_TOOLS_USED: {prefix}[{idx}] must be a {{name, version}} object")
            continue

        if not SAFE_PACKAGE_NAME_RE.fullmatch(raw_name):
            errors.append(f"INVALID_TOOLS_USED: {prefix}[{idx}].name must be a safe package name, got {raw_name!r}")
            continue

        canon = resolve_reviewed_package_name(raw_name)
        if canon not in REVIEWED_LIBRARIES:
            ver_note = f" (version {raw_ver!r})" if raw_ver is not None else ""
            errors.append(
                f"UNREVIEWED_TOOL: {prefix}[{idx}] declares unreviewed library {raw_name!r}{ver_note}; "
                f"allowed reviewed libraries: {sorted(REVIEWED_LIBRARIES)}"
            )
            continue
        if canon in declared:
            errors.append(f"DUPLICATE_TOOL: {prefix}[{idx}] duplicates library {canon!r}")
            continue
        declared.add(canon)
    return declared, errors


def validate_manifest_tools_used(manifest: Mapping[str, Any]) -> list[str]:
    """Validate optional ``tools_used`` entries in a dataset manifest against reviewed libraries."""
    if "tools_used" not in manifest:
        return []
    _, errors = _resolve_tools_used(manifest.get("tools_used"), require_version=True)
    return errors


def _pep440_epoch_major(version: str) -> tuple[int, int]:
    """Return (epoch, major) from a PEP 440 version string validated by PEP440_PINNED_VERSION_RE."""
    epoch_str, sep, rest = version.partition("!")
    epoch = int(epoch_str) if sep else 0
    core = rest if sep else version
    major_digits = re.match(r"^[0-9]+", core)
    return epoch, int(major_digits.group(0)) if major_digits else 0


def warn_manifest_tools_used_versions(
    manifest: Mapping[str, Any],
    sandbox_pins: Mapping[str, str],
) -> list[str]:
    """Return warning strings for declared ``tools_used`` versions that differ from sandbox pins."""
    tools_used = manifest.get("tools_used")
    if not isinstance(tools_used, (list, tuple)):
        return []
    warnings: list[str] = []
    for entry in tools_used:
        if not isinstance(entry, Mapping):
            continue
        raw_name = entry.get("name")
        raw_ver = entry.get("version")
        if not isinstance(raw_name, str) or not isinstance(raw_ver, str):
            continue
        canon = resolve_reviewed_package_name(raw_name)
        pinned = sandbox_pins.get(canon)
        if pinned is None or raw_ver == pinned:
            continue
        if _pep440_epoch_major(raw_ver) != _pep440_epoch_major(pinned):
            warnings.append(
                f"tools_used_version_mismatch: {canon} declared version '{raw_ver}' differs from "
                f"sandbox pin '{pinned}' (major version mismatch)"
            )
        else:
            warnings.append(
                f"tools_used_version_mismatch: {canon} declared version '{raw_ver}' differs from "
                f"sandbox pin '{pinned}'"
            )
    return warnings


def is_param_rebound(fn: ast.FunctionDef, name: str) -> bool:
    """Return True if ``name`` is assigned, deleted, imported, defined, or rebound inside ``fn``."""
    pos_args = fn.args.posonlyargs + fn.args.args
    first = pos_args[0] if pos_args else None
    for n in ast.walk(fn):
        if (
            (isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, (ast.Store, ast.Del)))
            or (isinstance(n, ast.arg) and n.arg == name and n is not first)
            or (isinstance(n, (ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name)
            or (isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == name)
            or (isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name == name)
            or (isinstance(n, ast.MatchMapping) and n.rest == name)
        ):
            return True
    return False


def _validate_rel_reader_path(rel: str) -> str | None:
    try:
        return validate_safe_relative_name(rel, "reader path")
    except UnsafeZipMemberError:
        return None


def extract_input_dir_relative_path(expr: ast.expr, folder_param: str) -> str | None:
    """Extract a safe relative path built directly from ``folder_param`` and literal string segments."""
    if isinstance(expr, ast.JoinedStr) and len(expr.values) == 2:
        first, second = expr.values
        if (
            isinstance(first, ast.FormattedValue)
            and isinstance(first.value, ast.Name)
            and first.value.id == folder_param
            and first.conversion == -1
            and first.format_spec is None
            and isinstance(second, ast.Constant)
            and isinstance(second.value, str)
            and second.value.startswith("/")
        ):
            return _validate_rel_reader_path(second.value[1:])
        return None

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        if (
            isinstance(expr.left, ast.Name)
            and expr.left.id == folder_param
            and isinstance(expr.right, ast.Constant)
            and isinstance(expr.right.value, str)
            and expr.right.value.startswith("/")
        ):
            return _validate_rel_reader_path(expr.right.value[1:])
        return None

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        parts: list[str] = []
        cur: ast.expr = expr
        while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
            if (
                not isinstance(cur.right, ast.Constant)
                or not isinstance(cur.right.value, str)
                or not cur.right.value
                or cur.right.value.startswith("/")
                or cur.right.value.endswith("/")
            ):
                return None
            parts.append(cur.right.value)
            cur = cur.left
        if isinstance(cur, ast.Name) and cur.id == folder_param and parts:
            parts.reverse()
            return _validate_rel_reader_path("/".join(parts))
        return None

    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and expr.func.attr == "format"
        and isinstance(expr.func.value, ast.Constant)
        and isinstance(expr.func.value.value, str)
        and len(expr.args) == 1
        and not expr.keywords
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id == folder_param
        and expr.func.value.value.startswith("{}/")
    ):
        tail = expr.func.value.value[3:]
        if "{" not in tail and "}" not in tail:
            return _validate_rel_reader_path(tail)

    return None


def resolve_declared_attr_chain(
    node: ast.Attribute,
    safe_declared_aliases: Mapping[str, str],
) -> tuple[str, str] | None:
    """Resolve an attribute chain rooted at a safe declared library alias to ('module'|'export', full_name)."""
    attrs: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        attrs.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name) or cur.id not in safe_declared_aliases:
        return None
    attrs.reverse()
    cur_mod = safe_declared_aliases[cur.id]
    for idx, attr in enumerate(attrs):
        if attr.startswith("_") or attr in {"test", "tests", "formula", "from_formula"}:
            return None
        next_mod = DECLARED_SUBMODULE_TRANSITIONS.get((cur_mod, attr))
        if next_mod is not None:
            cur_mod = next_mod
            continue
        if idx == len(attrs) - 1 and attr in DECLARED_ALLOWED_MODULES.get(cur_mod, frozenset()):
            if attr in FORBIDDEN_NAMES and not (cur_mod == "zarr" and attr == "open"):
                return None
            return ("export", f"{cur_mod}.{attr}")
        return None
    return ("module", cur_mod)


def validate_declared_reader_call(
    call: ast.Call,
    canonical_reader: str,
    folder_param: str | None,
    in_load_fn: set[int],
) -> tuple[str | None, str | None]:
    """Validate path pinning, read-only modes, and arguments for a declared library reader call."""
    spec = DECLARED_READER_SPECS[canonical_reader]
    if folder_param is None or id(call) not in in_load_fn:
        return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' must be called inside load_dataset(input_dir)"
    if any(isinstance(a, ast.Starred) for a in call.args) or any(kw.arg is None for kw in call.keywords):
        return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' must not use *args or **kwargs"

    kw_map: dict[str, ast.expr] = {}
    for kw in call.keywords:
        assert kw.arg is not None
        if kw.arg in kw_map:
            return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' received duplicate argument '{kw.arg}'"
        kw_map[kw.arg] = kw.value

    if call.args and spec.path_kw in kw_map:
        return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' received duplicate argument '{spec.path_kw}'"

    for fkw in spec.forbidden_kws:
        if fkw in kw_map:
            if fkw == "driver" and isinstance(kw_map[fkw], ast.Constant) and kw_map[fkw].value is None:
                continue
            return None, f"Line {call.lineno}: Disallowed keyword argument '{fkw}' in '{canonical_reader}'"

    if spec.max_pos_args is not None and len(call.args) > spec.max_pos_args:
        return (
            None,
            f"Line {call.lineno}: Declared reader '{canonical_reader}' accepts at most {spec.max_pos_args} positional argument(s)",
        )
    for pos_idx, fkw in spec.forbidden_pos_args:
        if len(call.args) > pos_idx:
            if fkw in kw_map:
                return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' received duplicate argument '{fkw}'"
            pos_expr = call.args[pos_idx]
            if fkw == "driver" and isinstance(pos_expr, ast.Constant) and pos_expr.value is None:
                continue
            return None, f"Line {call.lineno}: Disallowed positional argument '{fkw}' in '{canonical_reader}'"

    if spec.mode_kind in ("optional_r", "required_r"):
        if len(call.args) >= 2 and "mode" in kw_map:
            return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' received duplicate argument 'mode'"
        mode_expr = call.args[1] if len(call.args) >= 2 else kw_map.get("mode")
        if mode_expr is None:
            if spec.mode_kind == "required_r":
                return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' requires explicit mode='r'"
        elif not (isinstance(mode_expr, ast.Constant) and mode_expr.value == "r"):
            return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' only permits read-only mode='r'"
    elif spec.mode_kind == "backed_ro":
        if len(call.args) >= 2 and "backed" in kw_map:
            return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' received duplicate argument 'backed'"
        backed_expr = call.args[1] if len(call.args) >= 2 else kw_map.get("backed")
        if backed_expr is not None and not (
            isinstance(backed_expr, ast.Constant) and backed_expr.value in (None, False, "r")
        ):
            return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' only permits read-only backed=None/False/'r'"

    path_expr = call.args[0] if call.args else kw_map.get(spec.path_kw)
    if path_expr is None:
        return None, f"Line {call.lineno}: Declared reader '{canonical_reader}' is missing its path argument"

    rel_path = extract_input_dir_relative_path(path_expr, folder_param)
    if rel_path is None:
        return (
            None,
            f"Line {call.lineno}: Declared reader '{canonical_reader}' path must be built from load_dataset's "
            f"'{folder_param}' parameter plus a safe literal relative filename (e.g. f'{{{folder_param}}}/file')",
        )
    return rel_path, None


def _is_declared_expr(
    expr: ast.AST,
    tainted_names: set[str],
    tainted_funcs: set[str],
    *,
    exclude_to_attrs: bool = True,
    exclude_df_attrs: bool = False,
    local_fn_names: set[str] | None = None,
    baseline_call_roots: set[str] | None = None,
) -> bool:
    """Return True if ``expr`` evaluates to or carries a value obtained from a tracked library."""
    kw = {
        "exclude_to_attrs": exclude_to_attrs,
        "exclude_df_attrs": exclude_df_attrs,
        "local_fn_names": local_fn_names,
        "baseline_call_roots": baseline_call_roots,
    }
    if isinstance(expr, ast.Name):
        return expr.id in tainted_names
    if isinstance(expr, ast.Attribute):
        if exclude_df_attrs and expr.attr in _DF_VIEW_ATTRS:
            return False
        return _is_declared_expr(expr.value, tainted_names, tainted_funcs, **kw)
    if isinstance(expr, ast.Call):
        if exclude_to_attrs and isinstance(expr.func, ast.Attribute) and expr.func.attr in _BASELINE_CONVERSION_METHODS:
            return False
        if isinstance(expr.func, ast.Name):
            if expr.func.id in _SCALAR_CONVERTER_CALLS:
                return False
            if local_fn_names is not None and expr.func.id in local_fn_names:
                return expr.func.id in tainted_funcs
            if expr.func.id in tainted_funcs:
                return True
        if exclude_to_attrs and baseline_call_roots:
            if isinstance(expr.func, ast.Name) and expr.func.id in baseline_call_roots:
                return False
            if isinstance(expr.func, ast.Attribute) and _attr_root_name(expr.func) in baseline_call_roots:
                return False
        if _is_declared_expr(expr.func, tainted_names, tainted_funcs, **kw):
            return True
        if isinstance(expr.func, ast.Lambda) and _is_declared_expr(expr.func.body, tainted_names, tainted_funcs, **kw):
            return True
        return any(_is_declared_expr(a, tainted_names, tainted_funcs, **kw) for a in expr.args) or any(
            _is_declared_expr(k.value, tainted_names, tainted_funcs, **kw) for k in expr.keywords
        )
    if isinstance(expr, (ast.Subscript, ast.Starred)):
        return _is_declared_expr(expr.value, tainted_names, tainted_funcs, **kw)
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return any(_is_declared_expr(e, tainted_names, tainted_funcs, **kw) for e in expr.elts)
    if isinstance(expr, ast.Dict):
        return any(_is_declared_expr(v, tainted_names, tainted_funcs, **kw) for v in expr.values)
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return _is_declared_expr(expr.elt, tainted_names, tainted_funcs, **kw) or any(
            _is_declared_expr(g.iter, tainted_names, tainted_funcs, **kw) for g in expr.generators
        )
    if isinstance(expr, ast.DictComp):
        return (
            _is_declared_expr(expr.key, tainted_names, tainted_funcs, **kw)
            or _is_declared_expr(expr.value, tainted_names, tainted_funcs, **kw)
            or any(_is_declared_expr(g.iter, tainted_names, tainted_funcs, **kw) for g in expr.generators)
        )
    if isinstance(expr, ast.IfExp):
        return (
            _is_declared_expr(expr.body, tainted_names, tainted_funcs, **kw)
            or _is_declared_expr(expr.orelse, tainted_names, tainted_funcs, **kw)
        )
    if isinstance(expr, ast.NamedExpr):
        return _is_declared_expr(expr.value, tainted_names, tainted_funcs, **kw)
    if isinstance(expr, ast.BinOp):
        return (
            _is_declared_expr(expr.left, tainted_names, tainted_funcs, **kw)
            or _is_declared_expr(expr.right, tainted_names, tainted_funcs, **kw)
        )
    if isinstance(expr, ast.BoolOp):
        return any(_is_declared_expr(v, tainted_names, tainted_funcs, **kw) for v in expr.values)
    if isinstance(expr, ast.UnaryOp):
        return _is_declared_expr(expr.operand, tainted_names, tainted_funcs, **kw)
    return False


def _add_target_names(target: ast.AST, names: set[str]) -> bool:
    added = False
    for sub in ast.walk(target):
        if isinstance(sub, ast.Name) and sub.id not in names:
            names.add(sub.id)
            added = True
    return added


def _mark_lambda_params(lam: ast.Lambda, names: set[str]) -> bool:
    added = False
    for arg in [*lam.args.posonlyargs, *lam.args.args, *lam.args.kwonlyargs]:
        if arg.arg not in names:
            names.add(arg.arg)
            added = True
    if lam.args.vararg and lam.args.vararg.arg not in names:
        names.add(lam.args.vararg.arg)
        added = True
    if lam.args.kwarg and lam.args.kwarg.arg not in names:
        names.add(lam.args.kwarg.arg)
        added = True
    return added


def _collect_declared_bindings(
    tree: ast.AST,
    seed_names: set[str],
    *,
    exclude_to_attrs: bool = True,
    exclude_df_attrs: bool = False,
    baseline_call_roots: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """Propagate variable, lambda, container-method, and local-function bindings derived from ``seed_names``."""
    tainted_names = set(seed_names)
    tainted_funcs: set[str] = set()
    fn_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    fn_parents: dict[int, str] = {}
    lambda_defs: dict[str, list[ast.Lambda]] = {}

    def _index_fns(node: ast.AST, cur_fn: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_defs[node.name] = node
            cur_fn = node.name
        elif isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)) and node.value is not None and cur_fn is not None:
            fn_parents[id(node)] = cur_fn
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    lambda_defs.setdefault(tgt.id, []).append(node.value)
        for child in ast.iter_child_nodes(node):
            _index_fns(child, cur_fn)

    _index_fns(tree, None)
    kw_opts = {
        "exclude_to_attrs": exclude_to_attrs,
        "exclude_df_attrs": exclude_df_attrs,
        "local_fn_names": set(fn_defs),
        "baseline_call_roots": baseline_call_roots,
    }

    all_nodes = list(ast.walk(tree))
    changed = True
    while changed:
        changed = False
        for node in all_nodes:
            if isinstance(node, ast.Assign):
                if _is_declared_expr(node.value, tainted_names, tainted_funcs, **kw_opts):
                    for tgt in node.targets:
                        if _add_target_names(tgt, tainted_names):
                            changed = True
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                if _is_declared_expr(node.value, tainted_names, tainted_funcs, **kw_opts):
                    if _add_target_names(node.target, tainted_names):
                        changed = True
            elif isinstance(node, ast.AugAssign):
                if _is_declared_expr(node.value, tainted_names, tainted_funcs, **kw_opts):
                    if _add_target_names(node.target, tainted_names):
                        changed = True
            elif isinstance(node, ast.NamedExpr):
                if _is_declared_expr(node.value, tainted_names, tainted_funcs, **kw_opts):
                    if node.target.id not in tainted_names:
                        tainted_names.add(node.target.id)
                        changed = True
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None and _is_declared_expr(
                        item.context_expr, tainted_names, tainted_funcs, **kw_opts
                    ):
                        if _add_target_names(item.optional_vars, tainted_names):
                            changed = True
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                if _is_declared_expr(node.iter, tainted_names, tainted_funcs, **kw_opts):
                    if _add_target_names(node.target, tainted_names):
                        changed = True
            elif isinstance(node, ast.comprehension):
                if _is_declared_expr(node.iter, tainted_names, tainted_funcs, **kw_opts):
                    if _add_target_names(node.target, tainted_names):
                        changed = True
            elif isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)) and node.value is not None:
                fn_name = fn_parents.get(id(node))
                if fn_name and fn_name not in tainted_funcs and _is_declared_expr(
                    node.value, tainted_names, tainted_funcs, **kw_opts
                ):
                    tainted_funcs.add(fn_name)
                    changed = True
            elif isinstance(node, ast.Call):
                has_marked_arg = any(
                    _is_declared_expr(a, tainted_names, tainted_funcs, **kw_opts) for a in node.args
                ) or any(_is_declared_expr(kw.value, tainted_names, tainted_funcs, **kw_opts) for kw in node.keywords)
                if has_marked_arg:
                    if isinstance(node.func, ast.Attribute) and not (
                        exclude_to_attrs and node.func.attr in _BASELINE_CONVERSION_METHODS
                    ):
                        if _add_target_names(node.func.value, tainted_names):
                            changed = True
                    if isinstance(node.func, ast.Lambda):
                        if _mark_lambda_params(node.func, tainted_names):
                            changed = True
                    elif isinstance(node.func, ast.Name) and node.func.id in lambda_defs:
                        for lam in lambda_defs[node.func.id]:
                            if _mark_lambda_params(lam, tainted_names):
                                changed = True
                    for arg_expr in [*node.args, *(kw.value for kw in node.keywords)]:
                        if isinstance(arg_expr, ast.Lambda) and _mark_lambda_params(arg_expr, tainted_names):
                            changed = True
                if isinstance(node.func, ast.Name) and node.func.id in fn_defs:
                    fn = fn_defs[node.func.id]
                    pos_params = [a.arg for a in fn.args.posonlyargs + fn.args.args]
                    all_params = set(pos_params) | {a.arg for a in fn.args.kwonlyargs}
                    for idx, arg_expr in enumerate(node.args):
                        if isinstance(arg_expr, ast.Starred) and _is_declared_expr(
                            arg_expr, tainted_names, tainted_funcs, **kw_opts
                        ):
                            for pname in pos_params:
                                if pname not in tainted_names:
                                    tainted_names.add(pname)
                                    changed = True
                        elif idx < len(pos_params) and _is_declared_expr(
                            arg_expr, tainted_names, tainted_funcs, **kw_opts
                        ):
                            if pos_params[idx] not in tainted_names:
                                tainted_names.add(pos_params[idx])
                                changed = True
                    for kw in node.keywords:
                        if kw.arg is None and _is_declared_expr(kw.value, tainted_names, tainted_funcs, **kw_opts):
                            for pname in all_params:
                                if pname not in tainted_names:
                                    tainted_names.add(pname)
                                    changed = True
                        elif kw.arg in all_params and _is_declared_expr(
                            kw.value, tainted_names, tainted_funcs, **kw_opts
                        ):
                            if kw.arg not in tainted_names:
                                tainted_names.add(kw.arg)
                                changed = True
    return tainted_names, tainted_funcs


def _disallowed_non_tool_message(top: str, target_desc: str, lineno: int) -> str | None:
    """Return a non-misleading error if ``top`` is a refused stdlib or blocked library."""
    if top in sys.stdlib_module_names or top in {"os", "sys", "builtins", "posix", "nt"}:
        return (
            f"Line {lineno}: Disallowed stdlib/system {target_desc}; "
            "not permitted in adapters and cannot be requested via tools_used"
        )
    if top in FORBIDDEN_STDLIB_MODULES or top in {"patsy", "formulaic"}:
        return (
            f"Line {lineno}: Disallowed blocked module/library {target_desc}; "
            "not permitted in adapters and cannot be requested via tools_used"
        )
    return None


def lint_adapter_ast(code_or_path: str | Path, *, tools_used: Any = None) -> list[str]:
    """Return a list of AST hygiene violations in an adapter Python file."""
    if isinstance(code_or_path, Path):
        source = code_or_path.read_text(encoding="utf-8")
    else:
        source = code_or_path

    declared_pkgs, tool_errors = _resolve_tools_used(tools_used, require_version=False)
    declared_import_roots = {
        REVIEWED_LIBRARIES[pkg] for pkg in declared_pkgs if pkg not in BASELINE_REVIEWED_PACKAGES
    }

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [*tool_errors, f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    errors: list[str] = list(tool_errors)
    has_load_dataset = False
    sdk_aliases: set[str] = set()
    direct_sdk_readers: set[str] = set()
    direct_declared_readers: dict[str, str] = {}
    declared_reader_lines: dict[str, int] = {}
    allowed_import_roots: set[str] = set()
    declared_module_aliases: dict[str, str] = {}
    declared_alias_lines: dict[str, int] = {}
    declared_import_callables: set[str] = set()
    sklearn_agglom_roots: set[str] = set()
    allowed_import_callables: set[str] = set()
    import_bind_counts: dict[str, int] = {}
    local_def_names: set[str] = set()
    reassigned_names: set[str] = set()
    package_aliases: dict[str, set[str]] = {
        "numpy": set(),
        "scipy": set(),
        "scipy.spatial": set(),
        "pandas": set(),
        "pandas.api": set(),
        "re": set(),
    }

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_def_names.add(node.name)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            reassigned_names.add(node.id)
        else:
            for ident in _bound_identifier_names(node):
                reassigned_names.add(ident)

        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                top = parts[0]
                bound_name = alias.asname or top
                import_bind_counts[bound_name] = import_bind_counts.get(bound_name, 0) + 1
                if top == "a4b":
                    if alias.name != "a4b.sdk" or not alias.asname:
                        errors.append(f"Line {node.lineno}: Only 'import a4b.sdk as sdk' is allowed from a4b")
                    elif _is_forbidden_identifier(alias.asname):
                        errors.append(f"Line {node.lineno}: Disallowed alias '{alias.asname}' for a4b.sdk")
                    else:
                        sdk_aliases.add(alias.asname)
                elif alias.name in ALLOWED_IMPORTS:
                    if alias.asname and _is_forbidden_identifier(alias.asname):
                        errors.append(f"Line {node.lineno}: Disallowed alias '{alias.asname}' for '{alias.name}'")
                    else:
                        bound = alias.asname or top
                        allowed_import_roots.add(bound)
                        if alias.asname:
                            if alias.name in package_aliases:
                                package_aliases[alias.name].add(bound)
                        elif top in package_aliases:
                            package_aliases[top].add(bound)
                elif top in declared_import_roots:
                    if alias.name not in DECLARED_ALLOWED_MODULES:
                        errors.append(f"Line {node.lineno}: Disallowed submodule in import '{alias.name}'")
                    elif alias.asname and _is_forbidden_identifier(alias.asname):
                        errors.append(f"Line {node.lineno}: Disallowed alias '{alias.asname}' for '{alias.name}'")
                    else:
                        bound = alias.asname or top
                        allowed_import_roots.add(bound)
                        declared_module_aliases[bound] = alias.name if alias.asname else top
                        declared_alias_lines.setdefault(bound, node.lineno)
                elif top in IMPORT_ROOT_TO_REVIEWED_PKG:
                    pkg_name = IMPORT_ROOT_TO_REVIEWED_PKG[top]
                    errors.append(
                        f"Line {node.lineno}: UNDECLARED_TOOL: Disallowed import '{alias.name}'; "
                        f"reviewed library '{pkg_name}' must be declared in manifest.yaml tools_used"
                    )
                elif (non_tool_msg := _disallowed_non_tool_message(top, f"import '{alias.name}'", node.lineno)) is not None:
                    errors.append(non_tool_msg)
                else:
                    errors.append(
                        f"Line {node.lineno}: UNREVIEWED_TOOL: Disallowed import '{alias.name}'; "
                        f"library is not in the reviewed container allowlist ({', '.join(sorted(REVIEWED_LIBRARIES))})"
                    )

        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            parts = mod.split(".")
            top = parts[0]
            for a in node.names:
                if a.name != "*":
                    bound_name = a.asname or a.name
                    import_bind_counts[bound_name] = import_bind_counts.get(bound_name, 0) + 1
            if node.level > 0:
                errors.append(f"Line {node.lineno}: Disallowed import from '{mod}'")
            elif mod in ALLOWED_IMPORTS:
                if top == "a4b":
                    imported_names = {a.name for a in node.names}
                    if any(a.name == "*" for a in node.names):
                        errors.append(f"Line {node.lineno}: Wildcard imports are forbidden")
                    elif mod == "a4b" and imported_names == {"sdk"}:
                        for a in node.names:
                            alias_name = a.asname or "sdk"
                            if _is_forbidden_identifier(alias_name):
                                errors.append(f"Line {node.lineno}: Disallowed alias '{alias_name}' for a4b.sdk")
                            else:
                                sdk_aliases.add(alias_name)
                    elif mod == "a4b.sdk":
                        bad = imported_names - ALLOWED_SDK_EXPORTS
                        if bad:
                            errors.append(
                                f"Line {node.lineno}: Disallowed import {sorted(bad)} from a4b.sdk; "
                                f"allowed: {sorted(ALLOWED_SDK_EXPORTS)}"
                            )
                        for a in node.names:
                            if a.asname and _is_forbidden_identifier(a.asname):
                                errors.append(f"Line {node.lineno}: Disallowed alias '{a.asname}' for '{a.name}'")
                            elif a.name in ALLOWED_SDK_EXPORTS:
                                allowed_import_callables.add(a.asname or a.name)
                            if a.name in ALLOWED_SDK_READERS:
                                direct_sdk_readers.add(a.asname or a.name)
                    else:
                        errors.append(f"Line {node.lineno}: Only 'a4b.sdk' exports may be imported from a4b")
                else:
                    allowed_submods = PACKAGE_ALLOWED_SUBMODULES.get(mod)
                    disallowed_submods = PACKAGE_DISALLOWED_SUBMODULES.get(mod, set())
                    for a in node.names:
                        if allowed_submods is not None:
                            if a.name not in allowed_submods:
                                errors.append(
                                    f"Line {node.lineno}: Disallowed import '{a.name}' from '{mod}'; "
                                    f"allowed: {sorted(allowed_submods)}"
                                )
                            elif a.asname and _is_forbidden_identifier(a.asname):
                                errors.append(f"Line {node.lineno}: Disallowed alias '{a.asname}' in import from '{mod}'")
                            else:
                                bound = a.asname or a.name
                                allowed_import_roots.add(bound)
                                allowed_import_callables.add(bound)
                            continue
                        if (
                            a.name == "*"
                            or a.name.startswith("_")
                            or a.name.startswith(FORBIDDEN_IO_ATTR_PREFIXES)
                            or a.name in FORBIDDEN_IO_ATTR_EXACT
                            or a.name in FORBIDDEN_MODULE_ATTRS
                            or a.name == "types"
                            or (a.name in FORBIDDEN_NAMES and not (mod == "re" and a.name == "compile"))
                            or a.name.startswith(FORBIDDEN_REFLECTION_ATTR_PREFIXES)
                            or a.name in FORBIDDEN_REFLECTION_ATTR_EXACT
                            or a.name in disallowed_submods
                        ):
                            errors.append(f"Line {node.lineno}: Disallowed direct I/O or wildcard import '{a.name}' from '{mod}'")
                        elif a.asname and _is_forbidden_identifier(a.asname):
                            errors.append(f"Line {node.lineno}: Disallowed alias '{a.asname}' in import from '{mod}'")
                        else:
                            bound = a.asname or a.name
                            if mod == "pandas" and a.name == "api":
                                package_aliases["pandas.api"].add(bound)
                            elif mod == "scipy" and a.name == "spatial":
                                package_aliases["scipy.spatial"].add(bound)
                            if f"{mod}.{a.name}" in ALLOWED_IMPORTS:
                                allowed_import_roots.add(bound)
                            else:
                                allowed_import_callables.add(bound)
            elif top in declared_import_roots:
                if mod not in DECLARED_ALLOWED_MODULES:
                    errors.append(f"Line {node.lineno}: Disallowed import from '{mod}'")
                    continue
                allowed_exports = DECLARED_ALLOWED_MODULES[mod]
                for a in node.names:
                    if a.name == "*":
                        errors.append(f"Line {node.lineno}: Wildcard imports are forbidden")
                        continue
                    if a.asname and _is_forbidden_identifier(a.asname):
                        errors.append(f"Line {node.lineno}: Disallowed alias '{a.asname}' in import from '{mod}'")
                        continue
                    submod_target = DECLARED_SUBMODULE_TRANSITIONS.get((mod, a.name))
                    if submod_target is not None:
                        bound = a.asname or a.name
                        allowed_import_roots.add(bound)
                        declared_module_aliases[bound] = submod_target
                        declared_alias_lines.setdefault(bound, node.lineno)
                    elif a.name in allowed_exports and a.name not in FORBIDDEN_NAMES:
                        bound = a.asname or a.name
                        canonical = f"{mod}.{a.name}"
                        allowed_import_callables.add(bound)
                        declared_import_callables.add(bound)
                        if top == "sklearn" and a.name == "AgglomerativeClustering":
                            sklearn_agglom_roots.add(bound)
                        if canonical in DECLARED_READER_SPECS:
                            direct_declared_readers[bound] = canonical
                            declared_reader_lines.setdefault(bound, node.lineno)
                    else:
                        errors.append(
                            f"Line {node.lineno}: Disallowed import '{a.name}' from '{mod}'"
                        )
            elif top in IMPORT_ROOT_TO_REVIEWED_PKG:
                pkg_name = IMPORT_ROOT_TO_REVIEWED_PKG[top]
                errors.append(
                    f"Line {node.lineno}: UNDECLARED_TOOL: Disallowed import from '{mod}'; "
                    f"reviewed library '{pkg_name}' must be declared in manifest.yaml tools_used"
                )
            elif (non_tool_msg := _disallowed_non_tool_message(top, f"import from '{mod}'", node.lineno)) is not None:
                errors.append(non_tool_msg)
            else:
                errors.append(
                    f"Line {node.lineno}: UNREVIEWED_TOOL: Disallowed import from '{mod}'; "
                    f"library is not in the reviewed container allowlist ({', '.join(sorted(REVIEWED_LIBRARIES))})"
                )

    colliding_imports = {name for name, count in import_bind_counts.items() if count > 1}
    reassigned_names |= colliding_imports

    for sdk_name in sorted(sdk_aliases & (colliding_imports | local_def_names | reassigned_names)):
        errors.append(f"Ambiguous or shadowed a4b.sdk alias '{sdk_name}'")
    for mname in sorted(set(declared_module_aliases) & (colliding_imports | local_def_names | reassigned_names)):
        errors.append(
            f"Line {declared_alias_lines.get(mname, 1)}: Ambiguous or shadowed declared library alias '{mname}'"
        )
    for rname in sorted(set(direct_declared_readers) & (colliding_imports | local_def_names | reassigned_names)):
        errors.append(
            f"Line {declared_reader_lines.get(rname, 1)}: Ambiguous or shadowed declared reader '{rname}'"
        )

    all_non_pkg_bindings = local_def_names | allowed_import_callables | sdk_aliases | reassigned_names
    safe_def_names = local_def_names - reassigned_names - allowed_import_roots - allowed_import_callables - sdk_aliases
    safe_pkg_roots = allowed_import_roots - all_non_pkg_bindings
    safe_declared_module_aliases = {
        k: v for k, v in declared_module_aliases.items() if k not in all_non_pkg_bindings
    }
    safe_direct_declared_readers = {
        k: v
        for k, v in direct_declared_readers.items()
        if k not in (reassigned_names | local_def_names | allowed_import_roots | sdk_aliases)
    }
    safe_import_callables = (
        allowed_import_callables - reassigned_names - local_def_names - allowed_import_roots - sdk_aliases
    )
    safe_package_aliases = {k: v - all_non_pkg_bindings for k, v in package_aliases.items()}

    protected_pkg_names = set(allowed_import_roots | allowed_import_callables | sdk_aliases)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            rhs: ast.AST | None = None
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                rhs = node.value
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                rhs = node.value
                targets = [node.target]
            elif isinstance(node, ast.NamedExpr):
                rhs = node.value
                targets = [node.target]
            if rhs is None:
                continue
            rhs_root = (
                rhs.id if isinstance(rhs, ast.Name)
                else (_attr_root_name(rhs) if isinstance(rhs, ast.Attribute) else None)
            )
            if rhs_root in protected_pkg_names:
                for tgt in targets:
                    for sub in ast.walk(tgt):
                        if isinstance(sub, ast.Name) and sub.id not in protected_pkg_names:
                            protected_pkg_names.add(sub.id)
                            changed = True

    baseline_call_roots = sdk_aliases | {
        n for n in allowed_import_callables if n not in declared_import_callables
    }
    declared_value_names, declared_func_returns = _collect_declared_bindings(
        tree,
        set(declared_module_aliases) | declared_import_callables,
        exclude_to_attrs=True,
        exclude_df_attrs=True,
        baseline_call_roots=baseline_call_roots,
    )
    sklearn_agglom_seed = set(sklearn_agglom_roots)
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Attribute):
            res = resolve_declared_attr_chain(n.value, safe_declared_module_aliases)
            if res == ("export", "sklearn.cluster.AgglomerativeClustering"):
                for tgt in n.targets:
                    _add_target_names(tgt, sklearn_agglom_seed)
    sklearn_agglom_names, sklearn_agglom_funcs = _collect_declared_bindings(
        tree,
        sklearn_agglom_seed,
        exclude_to_attrs=False,
        baseline_call_roots=baseline_call_roots,
    )
    declared_local_fn_names = {
        n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    mutated_attrs = {
        n.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load)
    }

    sdk_attr_value_ids = {
        id(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in sdk_aliases
    }
    attr_parent_value_ids = {
        id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute)
    }
    call_func_ids = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    safe_format_call_func_ids = {
        id(n.func)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and _is_safe_literal_format_call(n)
    }

    load_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "load_dataset"), None)
    load_pos_args = (load_fn.args.posonlyargs + load_fn.args.args) if load_fn is not None else []
    folder_param = load_pos_args[0].arg if load_pos_args else None
    in_load_fn = {id(n) for n in ast.walk(load_fn)} if load_fn is not None else set()
    has_declared_reader_call = False

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "load_dataset":
            has_load_dataset = True

        for ident in _bound_identifier_names(node):
            if _is_forbidden_identifier(ident) or ident in sdk_aliases:
                errors.append(
                    f"Line {node.lineno}: Disallowed builtin, dunder, or sdk-shadowing identifier '{ident}'"
                )

        if isinstance(node, ast.Call):
            if any(kw.arg == "memory" for kw in node.keywords):
                errors.append(f"Line {node.lineno}: Disallowed 'memory=' keyword argument")
            if any(kw.arg is None and not _is_safe_literal_kwargs(kw.value) for kw in node.keywords):
                errors.append(
                    f"Line {node.lineno}: Disallowed dynamic **kwargs unpacking; "
                    "only dict literals with constant string keys (excluding 'memory') are permitted"
                )
            if isinstance(node.func, ast.Attribute):
                if node.func.attr == "copy":
                    is_safe_np_copy = (
                        isinstance(node.func.value, ast.Name)
                        and node.func.value.id in safe_package_aliases["numpy"]
                        and len(node.args) == 1
                        and not isinstance(node.args[0], ast.Starred)
                        and all(kw.arg in {"order", "subok"} for kw in node.keywords)
                    )
                    if not is_safe_np_copy and (
                        node.args or any(kw.arg not in {"deep", "order"} for kw in node.keywords)
                    ):
                        errors.append(
                            f"Line {node.lineno}: Disallowed arguments in '.copy()'; "
                            "only 'deep=' and 'order=' keyword arguments are allowed"
                        )
                elif node.func.attr == "set_params":
                    if node.args or any(kw.arg is None for kw in node.keywords):
                        errors.append(
                            f"Line {node.lineno}: Disallowed positional or **kwargs arguments in '.set_params()'"
                        )
            is_agglom = (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "AgglomerativeClustering")
                or _is_declared_expr(
                    node.func,
                    sklearn_agglom_names,
                    sklearn_agglom_funcs,
                    exclude_to_attrs=False,
                    local_fn_names=declared_local_fn_names,
                    baseline_call_roots=baseline_call_roots,
                )
            )
            if is_agglom and (
                any(isinstance(a, ast.Starred) for a in node.args) or len(node.args) >= 2
            ):
                errors.append(
                    f"Line {node.lineno}: Disallowed *args or extra positional arguments on AgglomerativeClustering"
                )

            if isinstance(node.func, ast.Name):
                fname = node.func.id
                if fname in safe_direct_declared_readers:
                    has_declared_reader_call = True
                    _, reader_err = validate_declared_reader_call(
                        node, safe_direct_declared_readers[fname], folder_param, in_load_fn
                    )
                    if reader_err:
                        errors.append(reader_err)
                elif _is_forbidden_identifier(fname):
                    errors.append(f"Line {node.lineno}: Disallowed builtin call '{fname}()'")
                elif (
                    fname.startswith(FORBIDDEN_IO_ATTR_PREFIXES)
                    and fname not in direct_sdk_readers
                    and fname not in direct_declared_readers
                ):
                    errors.append(f"Line {node.lineno}: Disallowed I/O call '{fname}()'; use a4b.sdk.read_tsv / read_csv")

            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                is_sdk_target = (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id in sdk_aliases
                )
                if not is_sdk_target:
                    root_name = _attr_root_name(node.func)
                    if root_name in safe_declared_module_aliases:
                        resolved = resolve_declared_attr_chain(node.func, safe_declared_module_aliases)
                        if resolved is None:
                            errors.append(
                                f"Line {node.lineno}: Disallowed call '.{attr}()' on declared library "
                                f"'{safe_declared_module_aliases[root_name]}'"
                            )
                        else:
                            kind, target = resolved
                            if kind == "module":
                                errors.append(
                                    f"Line {node.lineno}: Declared library module '{target}' is not callable"
                                )
                            elif target in DECLARED_READER_SPECS:
                                has_declared_reader_call = True
                                _, reader_err = validate_declared_reader_call(
                                    node, target, folder_param, in_load_fn
                                )
                                if reader_err:
                                    errors.append(reader_err)
                            elif _is_forbidden_attr_or_call(node.func, safe_package_aliases):
                                errors.append(f"Line {node.lineno}: Disallowed I/O or dynamic method '.{attr}()'")
                    elif root_name in declared_module_aliases:
                        pass
                    elif attr == "format" and id(node.func) not in safe_format_call_func_ids:
                        errors.append(
                            f"Line {node.lineno}: Disallowed dynamic '.format()' call; "
                            "use f-strings or literal .format() without attribute/subscript fields"
                        )
                    elif _is_forbidden_attr_or_call(node.func, safe_package_aliases):
                        errors.append(
                            f"Line {node.lineno}: Disallowed I/O or dynamic method '.{attr}()'; "
                            "all file reads must go through a4b.sdk.read_tsv / read_csv"
                        )
                    elif attr in DISPATCH_METHODS:
                        dispatch_err = _check_dispatch_call(
                            node, safe_def_names, safe_pkg_roots, safe_import_callables, sdk_aliases, mutated_attrs
                        )
                        if dispatch_err:
                            errors.append(dispatch_err)

        elif isinstance(node, ast.Attribute):
            attr = node.attr
            if isinstance(node.value, ast.Name) and node.value.id in sdk_aliases:
                if attr not in ALLOWED_SDK_EXPORTS:
                    errors.append(
                        f"Line {node.lineno}: Disallowed attribute '.{attr}' on '{node.value.id}' (a4b.sdk); "
                        f"allowed: {sorted(ALLOWED_SDK_EXPORTS)}"
                    )
                elif not isinstance(node.ctx, ast.Load):
                    errors.append(
                        f"Line {node.lineno}: Disallowed mutation of attribute '.{attr}' on '{node.value.id}' (a4b.sdk)"
                    )
                continue
            if not isinstance(node.ctx, ast.Load):
                root_name = _attr_root_name(node)
                if (
                    attr == "memory"
                    or root_name is None
                    or root_name in protected_pkg_names
                    or _is_declared_expr(
                        node.value,
                        declared_value_names,
                        declared_func_returns,
                        exclude_df_attrs=True,
                        local_fn_names=declared_local_fn_names,
                        baseline_call_roots=baseline_call_roots,
                    )
                    or attr not in _SAFE_LOCAL_STORE_ATTRS
                ):
                    errors.append(
                        f"Line {node.lineno}: Disallowed mutation of attribute '.{attr}'"
                    )
            if attr == "_asdict":
                continue
            if attr.startswith("__"):
                errors.append(f"Line {node.lineno}: Disallowed dunder attribute access '.{attr}'")
            elif attr.startswith("_"):
                errors.append(f"Line {node.lineno}: Disallowed private attribute access '.{attr}'")
            elif attr.startswith(FORBIDDEN_REFLECTION_ATTR_PREFIXES) or attr in FORBIDDEN_REFLECTION_ATTR_EXACT:
                errors.append(f"Line {node.lineno}: Disallowed frame/coroutine attribute access '.{attr}'")
            elif attr == "format":
                if id(node) not in call_func_ids:
                    errors.append(
                        f"Line {node.lineno}: Disallowed dynamic '.format' attribute reference; "
                        "use f-strings or literal .format() without attribute/subscript fields"
                    )
            else:
                root_name = _attr_root_name(node)
                if root_name in safe_declared_module_aliases:
                    resolved = resolve_declared_attr_chain(node, safe_declared_module_aliases)
                    if resolved is None:
                        errors.append(
                            f"Line {node.lineno}: Disallowed attribute '.{attr}' on declared library "
                            f"'{safe_declared_module_aliases[root_name]}'"
                        )
                    else:
                        kind, target = resolved
                        if kind == "module" and id(node) not in attr_parent_value_ids:
                            errors.append(
                                f"Line {node.lineno}: Declared library module '{target}' may not be aliased, returned, or passed directly"
                            )
                        elif kind == "export" and target in DECLARED_READER_SPECS and id(node) not in call_func_ids:
                            errors.append(
                                f"Line {node.lineno}: Declared reader '{target}' may only be called directly, not assigned or passed"
                            )
                    continue
                if root_name in declared_module_aliases:
                    continue
                if attr in DISPATCH_METHODS:
                    if id(node) not in call_func_ids and not _is_allowed_scipy_transform_attr(node, safe_package_aliases):
                        errors.append(
                            f"Line {node.lineno}: Disallowed non-call reference to '.{attr}'; "
                            "call it directly with an explicit callable or safe reducer"
                        )
                elif attr in {"copy", "set_params"} and id(node) not in call_func_ids:
                    errors.append(
                        f"Line {node.lineno}: Disallowed non-call reference to '.{attr}'; call '.{attr}()' directly"
                    )
                elif id(node) in call_func_ids and _is_forbidden_attr_or_call(node, safe_package_aliases):
                    continue
                elif _is_forbidden_attr_or_call(node, safe_package_aliases):
                    if attr.startswith(FORBIDDEN_IO_ATTR_PREFIXES) and attr not in ALLOWED_TO_ATTRS:
                        errors.append(
                            f"Line {node.lineno}: Disallowed I/O attribute reference '.{attr}'; "
                            "all file reads must use a4b.sdk.read_tsv / read_csv"
                        )
                    elif attr in {"filename", "root", "store"}:
                        errors.append(
                            f"Line {node.lineno}: Disallowed attribute '.{attr}'; "
                            f"use subscript access such as df['{attr}'] for DataFrame columns"
                        )
                    else:
                        errors.append(f"Line {node.lineno}: Disallowed attribute '.{attr}'")

        elif isinstance(node, ast.Name):
            if node.id in sdk_aliases and id(node) not in sdk_attr_value_ids:
                errors.append(
                    f"Line {node.lineno}: a4b.sdk alias '{node.id}' may only be accessed directly as "
                    f"'{node.id}.<export>', not aliased, passed, or rebound"
                )
            elif node.id in safe_declared_module_aliases and id(node) not in attr_parent_value_ids:
                errors.append(
                    f"Line {node.lineno}: Declared library '{node.id}' may only be accessed directly as "
                    f"'{node.id}.<attr>', not aliased, passed, or rebound"
                )
            elif node.id in safe_direct_declared_readers and id(node) not in call_func_ids:
                errors.append(
                    f"Line {node.lineno}: Declared reader '{node.id}' may only be called directly, not assigned or passed"
                )
            elif _is_forbidden_identifier(node.id) and id(node) not in call_func_ids:
                errors.append(
                    f"Line {node.lineno}: Disallowed builtin or reflection reference '{node.id}'"
                )

    if not has_load_dataset:
        errors.append("Adapter must define 'def load_dataset(input_dir):'")
    elif has_declared_reader_call and load_fn is not None:
        if folder_param is None:
            errors.append("load_dataset must accept at least one positional input_dir parameter")
        else:
            if load_fn.decorator_list or any(
                isinstance(n, ast.Name) and n.id == "load_dataset" for n in ast.walk(tree)
            ):
                errors.append(
                    "parse.py must not decorate, call, reference or reassign load_dataset, so its folder argument stays the one given"
                )
            if is_param_rebound(load_fn, folder_param):
                errors.append(
                    f"load_dataset's parameter '{folder_param}' must not be reassigned, so declared reads cannot leave the input folder"
                )

    return errors


def _sorted_tool_counts(counts: dict[str, int]) -> dict[str, int]:
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def count_declared_tools(
    datasets_root: str | Path = "datasets",
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Walk ``datasets/*/manifest.yaml``, validate manifests strictly, and count declared ``tools_used``."""
    import os
    import yaml
    from a4b.registry import find_repo_root
    from a4b.schema_validator import load_and_validate

    root_dir = Path(datasets_root)
    if root_dir.is_symlink():
        raise ValueError(f"Refusing symlinked datasets root: {root_dir}")
    if not root_dir.exists() or not root_dir.is_dir():
        raise ValueError(f"Datasets root is not a directory: {root_dir}")
    resolved_root = root_dir.resolve()

    if repo_root is not None:
        schema_root = Path(repo_root).resolve()
    else:
        try:
            schema_root = find_repo_root(resolved_root)
        except FileNotFoundError:
            try:
                schema_root = find_repo_root(None)
            except FileNotFoundError:
                schema_root = Path(__file__).resolve().parents[2]

    n_datasets = 0
    n_datasets_with_tools = 0
    total_tool_declarations = 0
    counts: dict[str, int] = {}
    versions: dict[str, dict[str, int]] = {}
    all_errors: list[str] = []

    for entry in sorted(os.scandir(root_dir), key=lambda e: e.name):
        entry_path = root_dir / entry.name
        if entry.is_symlink():
            raise ValueError(f"Refusing symlink inside datasets root: {entry_path}")
        if not entry.is_dir(follow_symlinks=False):
            continue
        if entry_path.resolve().parent != resolved_root:
            raise ValueError(f"Refusing symlink escape outside datasets root: {entry_path}")

        n_datasets += 1
        manifest_path = entry_path / "manifest.yaml"
        if manifest_path.is_symlink():
            raise ValueError(f"Refusing symlinked manifest.yaml: {manifest_path}")
        if not manifest_path.exists():
            all_errors.append(f"{entry.name}: missing manifest.yaml")
            continue
        if manifest_path.resolve().parent != entry_path.resolve():
            raise ValueError(f"Refusing symlink escape on manifest.yaml: {manifest_path}")

        rel_label = f"{entry.name}/manifest.yaml"
        try:
            raw_bytes = read_regular_file(manifest_path, label=rel_label)
            manifest = strict_bounded_load(raw_bytes.decode("utf-8"))
        except (ValueError, OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            all_errors.append(f"{rel_label}: {exc}")
            continue

        if not isinstance(manifest, dict):
            all_errors.append(f"{rel_label}: manifest.yaml must be a YAML mapping")
            continue

        ds_errors = [
            f"{rel_label}: SCHEMA: {err}"
            for err in load_and_validate(manifest, "dataset_manifest.schema.json", schema_root)
        ]
        ds_errors.extend(f"{rel_label}: {err}" for err in validate_manifest_tools_used(manifest))
        if ds_errors:
            all_errors.extend(ds_errors)
            continue

        tools = manifest.get("tools_used") or []
        if tools:
            n_datasets_with_tools += 1
        for item in tools:
            canon = resolve_reviewed_package_name(str(item["name"]))
            ver = str(item["version"])
            counts[canon] = counts.get(canon, 0) + 1
            ver_map = versions.setdefault(canon, {})
            ver_map[ver] = ver_map.get(ver, 0) + 1
            total_tool_declarations += 1

    if all_errors:
        raise ValueError("Invalid dataset manifest(s):\n" + "\n".join(all_errors))

    sorted_counts = _sorted_tool_counts(counts)
    sorted_versions = {tool: _sorted_tool_counts(versions[tool]) for tool in sorted_counts}
    return {
        "datasets_root": str(root_dir),
        "n_datasets": n_datasets,
        "n_datasets_with_tools": n_datasets_with_tools,
        "total_tool_declarations": total_tool_declarations,
        "counts": sorted_counts,
        "versions": sorted_versions,
    }


def format_declared_tools(summary: dict[str, Any]) -> str:
    """Render a human-readable summary of ``tools_used`` declarations across datasets."""
    n_ds = summary["n_datasets"]
    if summary["total_tool_declarations"] == 0:
        return f"Datasets scanned: {n_ds}; no declared tools_used."
    lines = [
        f"Datasets scanned: {n_ds} ({summary['n_datasets_with_tools']} declaring tools_used, "
        f"{summary['total_tool_declarations']} total declarations)",
        "Declared tools_used:",
    ]
    for name, cnt in summary["counts"].items():
        vers = ", ".join(f"{ver} ({vc})" for ver, vc in summary["versions"][name].items())
        lines.append(f"  {name}: {cnt} [{vers}]")
    return "\n".join(lines)
