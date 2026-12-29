#
# Copyright (c) 2026 vLLM Ascend contributors.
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
#

from __future__ import annotations

import nightly_result_label as nrl


def test_recipe_smoke_runs_join_the_nightly_failure_aggregate() -> None:
    assert ("recipe_smoke.yaml", "Recipe-Smoke") in nrl.WORKFLOWS
    assert nrl.parse_pr_number("Recipe-Smoke (PR) 42") == 42
    assert nrl.parse_pr_number("Nightly-A2 (PR) 42 [presmoke]") == 42
    assert nrl.parse_pr_number("Recipe-Smoke (scheduled)") is None


def test_recipe_smoke_failure_blocks_but_untriggered_recipe_does_not() -> None:
    nightly_ok = {"status": "completed", "conclusion": "success"}
    recipe_failed = {"status": "completed", "conclusion": "failure"}
    assert nrl.decide({"Nightly-A2": nightly_ok, "Recipe-Smoke": recipe_failed}) == "block"
    assert nrl.decide({"Nightly-A2": nightly_ok, "Recipe-Smoke": nightly_ok}) == "clear"
    # No Recipe-Smoke run exists for an untriggered Recipe PR: the aggregate
    # ignores it and keeps the PR green.
    assert nrl.decide({"Nightly-A2": nightly_ok}) == "clear"


def test_select_pr_runs_filters_by_recipe_title_and_presmoke() -> None:
    runs = [
        {"display_title": "Recipe-Smoke (PR) 42", "conclusion": "success"},
        {"display_title": "Recipe-Smoke (PR) 43", "conclusion": "failure"},
        {"display_title": "Nightly-A2 (PR) 42 [presmoke]", "conclusion": "failure"},
    ]
    assert nrl.select_pr_runs(runs, 42) == [runs[0]]
