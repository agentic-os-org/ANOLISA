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

"""ClawEval execution events shared by the offline trace readers."""

# Regrades and repeated terminal summaries are not new execution.
# A tuple also tolerates malformed, unhashable event types.
EXECUTION_EVENTS = ("message", "tool_dispatch", "audit_snapshot", "media_load", "compact")

# Headerless archives are valid, but a later header cannot own earlier evidence.
TRIAL_EVIDENCE = (*EXECUTION_EVENTS, "trace_end", "grading_result")
