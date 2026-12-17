"""Validation-only checkpoint selection; heldout scores never enter this policy."""
import math
from dataclasses import dataclass


class EarlyStop(Exception):
    pass


@dataclass
class ValidationStopper:
    patience: int = 2
    min_delta: float = 0.01
    best_loss: float = math.inf
    best_iteration: int = -1
    stale: int = 0
    patience_loss: float = math.inf

    def observe(self, loss, iteration):
        if not math.isfinite(loss):
            raise ValueError('Non-finite validation loss')
        improved = loss < self.best_loss
        if improved:
            self.best_loss, self.best_iteration = loss, iteration
        if loss < self.patience_loss - self.min_delta:
            self.patience_loss, self.stale = loss, 0
        else:
            self.stale += 1
        return improved, self.patience > 0 and self.stale >= self.patience
