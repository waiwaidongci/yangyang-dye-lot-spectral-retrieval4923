"""Register dye lot spectral retrieval business actions."""
from . import spectral_profiles, swatches, stock_certificates, spectral_search, blend_proposals


def configure(db):
    spectral_profiles.configure(db)
    swatches.configure(db)
    stock_certificates.configure(db)
    blend_proposals.configure(db)


ACTIONS = {
    "stage-spectrum-profile": spectral_profiles.stage,
    "activate-spectrum-profile": spectral_profiles.activate,
    "spectrum-profile": spectral_profiles.read,
    "spectrum-timeline": spectral_profiles.timeline,
    "spectrum-profile-diff": spectral_profiles.differing_keys,
    "ingest-swatch": swatches.ingest,
    "get-swatch": swatches.read,
    "swatch-revisions": swatches.history,
    "swatch-quarantine": swatches.exclusions,
    "certify-lot": stock_certificates.publish,
    "lot-certificate": stock_certificates.read,
    "lot-certificate-history": stock_certificates.history,
    "lot-coverage": stock_certificates.inspect,
    "recall-dye-lots": spectral_search.search,
    "explain-dye-lot": spectral_search.explain,
    "compare-spectra-days": spectral_search.compare,
    "issue-blend-proposal": blend_proposals.issue,
    "blend-proposal-status": blend_proposals.status,
    "revoke-blend-proposal": blend_proposals.cancel,
    "blend-proposal-history": blend_proposals.history,
    "audit-lot-certificates": stock_certificates.certificate_gaps,
    "spectral-tolerance": spectral_search.spectral_tolerance,
}
REPLAY_ACTIONS = ('stage-spectrum-profile', 'activate-spectrum-profile', 'ingest-swatch', 'certify-lot')
