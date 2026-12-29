# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Patch evaluation module using SWE-bench standard evaluation."""

from swe_runner.evaluation.models import EvalInstanceResult, EvalReport
from swe_runner.evaluation.service import (
    EvaluationError,
    PredictionInputError,
    _load_normalized_predictions,
    generate_report_text,
    run_evaluation,
    save_report_json,
)

__all__ = [
    "run_evaluation",
    "generate_report_text",
    "save_report_json",
    "_load_normalized_predictions",
    "EvalReport",
    "EvaluationError",
    "PredictionInputError",
    "EvalInstanceResult",
]
