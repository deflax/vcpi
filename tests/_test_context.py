"""Enter a fixture context and unwind it with unittest's LIFO cleanups."""

from typing import ContextManager, TypeVar
from unittest import TestCase


T = TypeVar("T")


def enter_context(test: TestCase, manager: ContextManager[T]) -> T:
    manager_type = type(manager)
    value = manager_type.__enter__(manager)
    test.addCleanup(manager_type.__exit__, manager, None, None, None)
    return value
