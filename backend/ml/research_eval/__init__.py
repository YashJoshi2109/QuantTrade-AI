"""Quantitative research and evaluation on the canonical point-in-time dataset (zone 07).

Offline research code. It takes only a dataset released by
``ml.pit_dataset.training.training_frame`` (the integrity gate's
``authorized_for_training``) and produces honest evidence for all 11 promotion
gates of ``ml.governance``:

    walk_forward   ordered signal-date folds, purge >= label window, embargo; strictly past training
    models         a small interface over the existing model code (ridge, LightGBM of ml.phase9_ic)
    evaluation     out-of-sample DA, daily cross-sectional IC, hit rate, ICIR; per fold and per regime;
                   placebo IC from retraining on labels permuted within each signal date
    regimes        market regimes from a point-in-time equal-weight index of the universe
    portfolio      OOS predictions -> long-only top-quantile weights -> ml.research_backtest; an
                   equal-weight universe benchmark and a no-skill (random-walk) Monte Carlo test
                   through the same engine and cost model; concentration from the engine's fills
    pipeline       the evidence bundle, the 11-gate report, robustness re-runs and the local
                   registration of a candidate version record with lineage
    review         a reviewer summary of a candidate; nothing here approves or promotes

Nothing here is imported by the web request path (``app/``), starts a job,
touches a scheduler or reads the network; tests enforce the import boundary.
Submodules are imported explicitly; importing this package is free.
"""

__all__ = ["config", "evaluation", "models", "pipeline", "portfolio", "regimes", "review", "walk_forward"]
