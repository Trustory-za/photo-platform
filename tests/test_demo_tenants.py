import dataclasses

import pytest

import demo_tenants

SLUGS = {"pro-sportlens", "school-sportlens", "government-media-archive"}


def test_registry_allow_list_is_fixed():
    assert {t.slug for t in demo_tenants.list_tenants()} == SLUGS


def test_get_tenant_known_and_unknown():
    t = demo_tenants.get_tenant("pro-sportlens")
    assert t.watermark_text == "© Pro SportLens DEMO"
    assert t.accent.startswith("#") and len(t.accent) == 7
    assert demo_tenants.get_tenant("nope") is None
    assert demo_tenants.get_tenant("../etc") is None
    assert demo_tenants.get_tenant("") is None
    assert demo_tenants.get_tenant(None) is None


def test_config_is_frozen_and_segments_differ():
    t = demo_tenants.get_tenant("school-sportlens")
    with pytest.raises(dataclasses.FrozenInstanceError):
        t.slug = "x"
    segs = {x.slug: x.segment for x in demo_tenants.list_tenants()}
    assert len(set(segs.values())) == 3
    assert "department" in demo_tenants.get_tenant("government-media-archive").enabled_fields
    assert "department" not in demo_tenants.get_tenant("pro-sportlens").enabled_fields


def test_require_tenant_raises_keyerror():
    with pytest.raises(KeyError):
        demo_tenants.require_tenant("bogus")
