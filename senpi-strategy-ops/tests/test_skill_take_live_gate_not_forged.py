"""The take-live gate for uploaded code is the user's real-money check. An agent that could not get
past it edited the simulation's folder, wrote `.package.json` by hand and went live through the
runtime CLI (M418867, 2026-12-16). The skill forbids that and says when to stop."""

import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parent.parent
SKILL = " ".join((OPS / "SKILL.md").read_text().split())
UPLOADED = SKILL[SKILL.find("**A strategy an outside AI uploaded**"):SKILL.find("**Taking a simulation live**")]
TAKE_LIVE = SKILL[SKILL.find("**Taking a simulation live**"):SKILL.find("**Running variations** (")]


class TheGateIsNeverForged(unittest.TestCase):
    def test_no_gate_file_is_written_edited_or_deleted(self):
        self.assertIn("edit its folder, write, edit or delete a file the gate reads", UPLOADED)
        for f in ("`.package.json`", "`live-code-approvals.json`", "`uploaded-code-digests.json`"):
            self.assertIn(f, UPLOADED)
        self.assertIn("or deploy it any other way", UPLOADED)

    def test_it_says_why_and_which_package_goes_live(self):
        self.assertIn("the gate is the user's check that real money runs only code they approved", UPLOADED)
        self.assertIn("the box always deploys the simulation's own package", UPLOADED)

    def test_two_approvals_still_refused_stops(self):
        self.assertIn("Refused after two approvals: stop; tell the user to report it to Senpi support.", UPLOADED)

    def test_a_null_package_id_refused_anyway_follows_the_uploaded_rule(self):
        self.assertIn("(null `packageId`: usually no code approval; refused anyway: the rule above)", TAKE_LIVE)
        self.assertNotIn("a null `packageId` is not uploaded code", SKILL)


if __name__ == "__main__":
    unittest.main()
