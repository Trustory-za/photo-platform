"""demo_tenants.py — fixed allow-list of synthetic demo tenants.

A tenant slug may only be used to build a filesystem path after it has been
validated against this registry (see demo_store). All tenants are fictional.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TenantConfig:
    slug: str
    name: str
    segment: str
    tagline: str
    watermark_text: str
    accent: str
    enabled_fields: tuple[str, ...]

    def public_profile(self) -> dict:
        return {
            "slug": self.slug,
            "name": self.name,
            "segment": self.segment,
            "tagline": self.tagline,
            "accent": self.accent,
            "enabled_fields": list(self.enabled_fields),
        }


_TENANTS: dict[str, TenantConfig] = {
    t.slug: t
    for t in (
        TenantConfig(
            slug="pro-sportlens",
            name="Pro SportLens",
            segment="pro",
            tagline="Match-day imagery for clubs, leagues and sponsors (synthetic demo).",
            watermark_text="© Pro SportLens DEMO",
            accent="#0B6E4F",
            enabled_fields=("people", "team", "rights_holder", "usage_terms"),
        ),
        TenantConfig(
            slug="school-sportlens",
            name="School SportLens",
            segment="school",
            tagline="A safe, consent-aware photo archive for school sport (synthetic demo).",
            watermark_text="© School SportLens DEMO",
            accent="#1D4ED8",
            enabled_fields=("people", "team"),
        ),
        TenantConfig(
            slug="government-media-archive",
            name="Government Media Archive",
            segment="government",
            tagline="Rights-managed public-sector media with release tracking (synthetic demo).",
            watermark_text="© Government Media Archive DEMO",
            accent="#7C2D12",
            enabled_fields=("department", "location", "rights_holder", "usage_terms", "release_status"),
        ),
    )
}


def list_tenants() -> list[TenantConfig]:
    return list(_TENANTS.values())


def get_tenant(slug) -> TenantConfig | None:
    """Return the tenant config for an allow-listed slug, else None."""
    if not isinstance(slug, str):
        return None
    return _TENANTS.get(slug)


def require_tenant(slug) -> TenantConfig:
    tenant = get_tenant(slug)
    if tenant is None:
        raise KeyError("unknown tenant")
    return tenant
