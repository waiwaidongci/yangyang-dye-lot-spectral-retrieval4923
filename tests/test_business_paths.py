from service.domain import spectral_profiles
from tests.business_support import RoutedCase


class SpectralStockWorkflow(RoutedCase):
    def test_profile_cannot_disable_all_wavelength_weights(self):
        with self.assertRaisesRegex(ValueError, "nonzero weight"):
            spectral_profiles.normalize_settings(self.spec["settings"] | {"weights": [0] * 6})

    def test_booleans_are_not_reflectance_readings(self):
        with self.assertRaises(ValueError):
            spectral_profiles.vector([1, 2, 3, 4, 5, True], "reflectance", 0, 10000)

    def test_material_proposal_preserves_total_grams(self):
        self.populate()
        recipe = self.issue()["result"]["blend_proposal"]
        self.assertEqual((recipe["lot_grams"], recipe["base_grams"]), (5950, 1050))
        self.assertEqual(recipe["stock_at_check"], 8500)
        self.assertEqual(recipe["rms_delta"], 10.0)

    def test_revision_needs_new_certificate(self):
        self.populate()
        self.submit(2)
        pending = self.call(14, self.query(key=self.key))
        self.assertEqual(pending["reason"], "pending_sample_review")
        self.approve(2, config=self.spec["control"] | {"certified_revision": 2}, begins=self.day)
        self.assertIsNotNone(self.call(14, self.query(key=self.key))["result"])

    def test_rejects_inadequate_material_contribution(self):
        self.populate()
        data = self.query(key=self.key, client="ops", client_ref="small", blend_factor=1)
        self.assertEqual(self.rejects(422, 16, data), "invalid_action_input")

    def test_distance_threshold_uses_exact_squared_values(self):
        target = [v + 200 for v in self.spec["record"]["reflectance"]]
        criteria = self.spec["criteria"] | {"target": target}
        self.set_policy(self.spec["settings"] | {"max_delta": 200})
        self.submit()
        self.approve()
        self.assertEqual(self.call(13, self.query(criteria=criteria))["total"], 1)
        self.set_policy(self.spec["settings"] | {"max_delta": 199}, "v2", self.day)
        self.assertEqual(self.call(13, self.query(criteria=criteria))["total"], 0)
