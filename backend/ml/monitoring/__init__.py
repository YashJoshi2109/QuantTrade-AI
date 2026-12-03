"""Offline monitoring of the live model version, tied to the governance
registry. Not scheduled inside the API process: run it as a command
(``python -m ml.monitoring``) or from the manual ``ml-monitoring`` workflow.

* ``interfaces``  what the job reads (protocols + in-memory fakes).
* ``job``         the checks, the immutable report, and the proposal a breach opens.

See docs/ML_MODEL_GOVERNANCE.md.
"""
