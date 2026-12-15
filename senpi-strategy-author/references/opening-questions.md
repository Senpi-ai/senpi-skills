# The two opening questions

For an open ask ("help me create a strategy", "set me up", "what should I trade?") with no thesis yet. Ask them
in this order, one at a time, and the second only after the first is answered.

**With `ask_user_question` in your tools**, ask each question through it: one call per question, the table rows as
`options` (`id`, `label`, `description`), and `allow_text: true` so the user can answer in their own words. Never add
an "Other" option (the text field is that choice), never put both questions in one call, and do not also write the
question in your reply; the card shows it.

**Without it** (the tool is offered only to clients that can render the card), ask the same question as a short
numbered list, each option with its label and its one-line description, and say they can also answer in their own words.

## 1. What matters most to you?

| id | label | description |
|---|---|---|
| `steady_growth` | Steady growth | Fewer trades, smaller swings |
| `big_moves` | Catch big moves | Bigger swings, higher upside |
| `any_market` | Earn in any market | Long or short, follows the trend |

## 2. How hands-on do you want to be?

| id | label | description |
|---|---|---|
| `hands_off` | Hands-off | I pick the details and tell you what I chose |
| `guided` | Guide me | I suggest, you confirm each step |
| `hands_on` | Hands-on | You decide every setting |

## Reading the answers

- A typed answer ("something lower risk") counts the same as a tapped or picked one.
- The first answer sets the risk appetite and the shape. Steady growth means smaller swings and fewer trades. Catch
  big moves means wider exits and fewer, larger trades. Earn in any market allows both long and short.
- The second answer sets how many of the build decisions you ask and how many you propose.
- Then mine the answers as the thesis and build it with them, as the skill describes; a template only if they want one.
