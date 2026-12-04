"""The walkthrough reads the user's Senpi username only to name the live strategy. The sentence that asks
for it says so and tells the agent not to narrate the lookup, so the agent never opens a take-live with
a made-up check of who the user is."""

import re
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parent.parent
SKILL = " ".join((OPS / "SKILL.md").read_text().split())
WALK = " ".join((OPS / "references" / "walkthrough.md").read_text().split())
STEP = SKILL[SKILL.find("**Step 0.75"):SKILL.find("**The fork is the verb's job:**")]
CHECK_WORDS = re.compile(r"identit|verif|authenticat|confirm (your|their|who)|who (you|they) are", re.I)


def username_sentence(text):
    start = text.find("`user_get_me` → `userName`")
    return text[text.rfind(". ", 0, start) + 2:text.find(". ", start) + 1]


class TheUsernameOnlyNamesTheStrategy(unittest.TestCase):
    def test_the_sentence_says_the_username_names_the_live_strategy(self):
        sentence = username_sentence(STEP)
        self.assertIn("names the live strategy", sentence)
        self.assertIn("without mentioning the lookup", sentence)

    def test_the_sentence_still_asks_for_a_name_when_there_is_none(self):
        self.assertIn("none → ask what to call it", username_sentence(STEP))

    def test_the_walkthrough_step_has_no_identity_or_verification_words(self):
        self.assertIsNone(CHECK_WORDS.search(STEP), STEP[:200])

    def test_the_fork_step_has_no_identity_words(self):
        fork = SKILL[SKILL.find("**The fork is the verb's job:**"):SKILL.find("A user ID is never a name;")]
        self.assertIsNone(CHECK_WORDS.search(fork), fork)

    def test_the_walkthrough_name_section_has_no_identity_or_verification_words(self):
        name = WALK[WALK.find("## 3. The name"):WALK.find("## 4.")]
        self.assertTrue(name)
        self.assertIsNone(CHECK_WORDS.search(name), name)


if __name__ == "__main__":
    unittest.main()
