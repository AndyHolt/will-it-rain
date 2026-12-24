"""A broken registered champion must never be interpreted as a first run."""

import pickle
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import joblib
import lightgbm as lgb
import pandas as pd
import pytest
from google.api_core.exceptions import NotFound
from pydantic import ValidationError
from sklearn.isotonic import IsotonicRegression

from will_it_rain_shared.champion import load_champion


@pytest.fixture
def registry(monkeypatch):
    parent = SimpleNamespace(resource_name="projects/test/locations/test/models/123")
    production = SimpleNamespace(
        uri="gs://bucket/models/123",
        version_id="2",
        resource_name=parent.resource_name + "@production",
    )
    listing = Mock(return_value=[parent])
    lookup = Mock(return_value=production)
    bucket = Mock()
    bucket.list_blobs.return_value = []
    client = Mock()
    client.bucket.return_value = bucket
    lookup.list = listing
    monkeypatch.setattr("will_it_rain_shared.champion.aiplatform.Model", lookup)
    monkeypatch.setattr("will_it_rain_shared.champion.storage.Client", Mock(return_value=client))
    return listing, lookup, production, bucket


def load():
    return load_champion(model_display_name="rain", project="test", location="test")


def test_only_missing_parent_or_alias_is_first_run(registry):
    listing, lookup, _, _ = registry
    listing.return_value = []
    assert load() is None
    listing.return_value = [SimpleNamespace(resource_name="parent")]
    lookup.side_effect = [NotFound("alias absent"), SimpleNamespace(resource_name="parent")]
    assert load() is None
    lookup.side_effect = [NotFound("alias absent"), NotFound("parent deleted")]
    with pytest.raises(NotFound, match="parent deleted"):
        load()


def test_lookup_and_list_errors_propagate(registry):
    listing, lookup, _, _ = registry
    listing.side_effect = RuntimeError("registry unavailable")
    with pytest.raises(RuntimeError, match="registry unavailable"):
        load()
    listing.side_effect = None
    listing.return_value = [SimpleNamespace(resource_name="parent")]
    lookup.side_effect = RuntimeError("permission denied")
    with pytest.raises(RuntimeError, match="permission denied"):
        load()
    listing.return_value = [
        SimpleNamespace(resource_name="one"),
        SimpleNamespace(resource_name="two"),
    ]
    with pytest.raises(RuntimeError, match="Expected one parent"):
        load()


def test_invalid_uri_missing_or_ambiguous_bundle_fail(registry):
    _, _, production, bucket = registry
    production.uri = "file:///tmp/model"
    with pytest.raises(RuntimeError, match="invalid artifact URI"):
        load()
    production.uri = "gs://bucket/models/123"
    with pytest.raises(RuntimeError, match="found 0"):
        load()
    bucket.list_blobs.return_value = [
        SimpleNamespace(name="models/123/model.joblib"),
        SimpleNamespace(name="models/123/other.joblib"),
    ]
    with pytest.raises(RuntimeError, match="found 2"):
        load()
    # A sibling prefix cannot satisfy the registered artifact URI.
    bucket.list_blobs.return_value = [SimpleNamespace(name="models/1234/model.joblib")]
    with pytest.raises(RuntimeError, match="found 0"):
        load()


def test_download_and_invalid_bundle_fail(registry):
    _, _, _, bucket = registry
    blob = Mock()
    blob.name = "models/123/model.joblib"
    bucket.list_blobs.return_value = [blob]
    blob.download_to_filename.side_effect = OSError("download failed")
    with pytest.raises(OSError, match="download failed"):
        load()
    # BINGET refers to memo slot 0, which this pickle never populated.
    invalid_pickle = pickle.BINGET + b"\x00" + pickle.STOP
    blob.download_to_filename.side_effect = lambda path: Path(path).write_bytes(invalid_pickle)
    with pytest.raises(pickle.UnpicklingError):
        load()
    blob.download_to_filename.side_effect = lambda path: joblib.dump({"schema_version": 99}, path)
    with pytest.raises(ValidationError):
        load()


def test_valid_legacy_bundle_loads_without_discriminator(registry, tmp_path):
    _, _, _, bucket = registry
    model = lgb.LGBMClassifier(n_estimators=3, min_child_samples=1, verbosity=-1)
    model.fit(pd.DataFrame({"ukmo__rain": [0.0, 1.0, 0.0, 1.0]}), [0, 1, 0, 1])
    calibrator = IsotonicRegression(out_of_bounds="clip").fit([0.0, 1.0], [0.0, 1.0])
    source = tmp_path / "source.joblib"
    joblib.dump(
        {
            "model": model,
            "calibrator": calibrator,
            "threshold": 0.5,
            "feature_cols": ["ukmo__rain", "hour_of_day", "month"],
            "lag_hours": [],
            "sparse_columns": [],
        },
        source,
    )
    blob = Mock()
    blob.name = "models/123/model.joblib"
    blob.download_to_filename.side_effect = lambda path: Path(path).write_bytes(source.read_bytes())
    bucket.list_blobs.return_value = [blob]
    champion = load()
    assert champion is not None
    assert champion.version_id == "2"
    assert champion.trained_model.schema_version == 1
    bucket.list_blobs.assert_called_with(prefix="models/123/")
