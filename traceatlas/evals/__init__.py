"""Evaluation harness for measuring TraceAtlas accuracy, coverage, and audit integrity."""

__all__ = ['evaluate_results', 'load_benchmark', 'run_benchmark']


def __getattr__(name: str):
    if name in __all__:
        from . import runner

        return getattr(runner, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
