import errno
import math
import random
from collections.abc import Callable
from dataclasses import dataclass, field


class TransientFailure(Exception):
    pass


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.2
    max_delay: float = 2.0
    random_value: Callable[[], float] = field(default=random.random, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if not all(math.isfinite(x) and x >= 0 for x in (self.base_delay, self.max_delay)):
            raise ValueError("Retry delays must be finite and nonnegative")

    def delay(self, attempt_no: int) -> float:
        jitter = self.random_value()
        if not 0 <= jitter <= 1:
            raise ValueError("Jitter must be between zero and one")
        return min(self.max_delay, self.base_delay * 2.0 ** min(attempt_no - 1, 30)) * jitter


def is_transient(error: Exception) -> bool:
    if isinstance(error, TransientFailure):
        return True
    return (
        isinstance(error, OSError)
        and not isinstance(error, TimeoutError)
        and error.errno
        not in {
            errno.EINVAL,
            errno.ENOENT,
            errno.EPERM,
            errno.EACCES,
            errno.ENOTDIR,
            errno.EISDIR,
            errno.ENOEXEC,
        }
    )
