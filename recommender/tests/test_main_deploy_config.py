# SPDX-License-Identifier: AGPL-3.0-or-later
"""The example config and the ConfigMap mirror the built-in defaults (the ConfigMap is dry-run)."""

from __future__ import annotations

from pathlib import Path

import yaml

from jvm_vpa_recommender.config import load_config
from jvm_vpa_recommender.models import AppConfig

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "recommender"


def test_example_config_equals_defaults():
    assert load_config(str(DEPLOY / "config.example.yaml")) == AppConfig()


def test_configmap_embeds_the_example_config():
    # The only deliberate difference: the shipped manifest starts in dry-run mode.
    shipped = yaml.safe_load(
        yaml.safe_load((DEPLOY / "configmap.yaml").read_text())["data"]["config.yaml"]
    )
    example = yaml.safe_load((DEPLOY / "config.example.yaml").read_text())
    assert shipped.pop("dry_run") is True
    assert shipped == {k: v for k, v in example.items() if k != "dry_run"}
