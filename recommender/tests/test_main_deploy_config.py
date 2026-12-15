# SPDX-License-Identifier: AGPL-3.0-or-later
"""The shipped example config and ConfigMap must mirror the built-in defaults."""

from __future__ import annotations

from pathlib import Path

import yaml

from jvm_vpa_recommender.config import load_config
from jvm_vpa_recommender.models import AppConfig

DEPLOY = Path(__file__).resolve().parents[2] / "deploy" / "recommender"


def test_example_config_equals_defaults():
    assert load_config(str(DEPLOY / "config.example.yaml")) == AppConfig()


def test_configmap_embeds_the_example_config():
    cm = yaml.safe_load((DEPLOY / "configmap.yaml").read_text())
    example = yaml.safe_load((DEPLOY / "config.example.yaml").read_text())
    assert yaml.safe_load(cm["data"]["config.yaml"]) == example
