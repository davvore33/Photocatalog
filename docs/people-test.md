# People test sheet (Phase 2b, part 2)

One copy per person. Method and exit criteria: [ux-review.md](ux-review.md) §4. You say nothing except the task; after five minutes a task is **failed**. A finding that two people hit is **High**; one person, **Medium**, unless it blocks the task.

## Before

- [ ] A catalog of at least a few hundred of *their kind* of photos, already tagged. **Not** your private photos if the person is not you: faces and events do not belong in someone else's test.
- [ ] One folder of untagged photos that is not in the catalog (task 4).
- [ ] For task 5 only: `[files] allow_changes = true`, and a **copy** of a JPEG in a scratch folder that is in the catalog. The file is rewritten for real.
- [ ] Viewer started (`photocatalog serve`), a fresh browser window, the language they read best (the language cookie).
- [ ] You know where you will sit: beside them, not in front of the screen, and you will not point.

## The person

| | |
|---|---|
| Code (no name needed) | P__ |
| Date | |
| Age range / how they use photos | |
| Computer and browser | |
| Has used a photo manager before? | |
| Language of the viewer | it / en |

Say aloud, once: "I am testing the program, not you. If something is confusing, that is the program's fault and that is what I want to find. Please say what you are thinking as you go. I will not be able to help."

## Tasks

Read each one aloud, once. Start the clock when you finish reading.

| # | Task | Result | Time | First wrong click or hesitation | One quote |
|---|---|---|---|---|---|
| 1 | "Find the photos of a beach." (pick any subject that exists in the catalog) | done / with help / failed | | | |
| 2 | "Find the photos you took in <month, year>." | done / with help / failed | | | |
| 3 | "Open the original file of one of them in your photo program." | done / with help / failed | | | |
| 4 | "Add the photos in this folder to the catalog." | done / with help / failed | | | |
| 5 | (optional) "This photo has the wrong date. Fix it to <date>." / "Take this one out of the catalog but keep the file." | done / with help / failed | | | |

"With help" means you had to say or point at anything. For task 4: a person with no Ollama is a finding about Phase 3, not a failure here.

## While they work (tick what you saw)

- [ ] Clicked something that does nothing: ______
- [ ] Looked for a button that is not there: ______
- [ ] Did not notice an error or a confirmation message: ______
- [ ] Used the keyboard to move around when they did not have to: ______
- [ ] Did not understand a word (Italian or English) on the page: ______
- [ ] Task 5: understood before confirming what would change in the file: yes / no
- [ ] Task 5: understood that the file itself is rewritten and there is no undo: yes / no

## After (ask, in this order)

1. What was the hardest part?
2. Was there anything you did not trust the program to do? Why?
3. What would you expect to see on the first screen that was not there?
4. (After task 5) Before you pressed confirm, what did you think would happen to the file?

## For you

| Finding | Task | Seen by (P__) | Severity | Fix |
|---|---|---|---|---|
| | | | | |

After the last person: merge the findings into `ux-review.md` §1 (number them on from the last one), fix every High, and say in the roadmap which phase each Medium goes to.
