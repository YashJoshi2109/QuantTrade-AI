"""Model governance: the one 11-gate promotion framework, plus model
versioning, the audit log and rollback.

* ``config``    loads ``configs/promotion_gates.yaml`` and refuses a config
                whose content hash has no approval record.
* ``gates``     evaluates the 11 gates on one evidence bundle.
* ``adapters``  build the evidence bundle from existing pipeline outputs.
* ``registry``  version records, audit log, atomic promote / rollback
                (imports the database models; import it explicitly).

See docs/ML_MODEL_GOVERNANCE.md.
"""
from ml.governance.config import (  # noqa: F401
    GateConfig, GateConfigError, ProductionMinimumViolation, UnapprovedThresholdChange, load_config,
)
from ml.governance.gates import evaluate, summary, verify_report  # noqa: F401
