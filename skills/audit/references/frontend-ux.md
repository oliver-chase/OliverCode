# Interface checks

Load this from any audit route whose target has a user interface. Cover every screen a person reaches, admin and public alike.

- **One design system:** no inline styles, and no colors, sizes or spacing outside the token sheet. One radius scale and one accent, and every class a script adds exists in the stylesheet. A repo with no check that enforces this gets a story to add one
- **Shared components:** a repeated piece of markup goes through one shared component. Two pages with their own copy of a render function are a finding
- **User flow:** walk each main journey end to end. Every step is reachable from the one before, an empty state points to the next step, and the confirmation after an action says what happened
- **Journey docs:** the repo's flow doc matches the shipped screens page by page
- **Accessibility:** a visible focus ring on every control, no keyboard traps, a logical tab order, a label on every input, a name on every button, WCAG AA contrast, touch targets that work on a phone, a touch path for every hover action, and captions or alt text on media
- **Measured:** `probe_layout` in `skills/audit/scripts/screens.py` measures the sizes, keyboard and dark-mode checks below in the open page, the font sizes in use, parts drawn more than one way and pop-ups that differ. A fault that stops use is filed, a design change is listed for the owner
- **Failure states:** `probe_failure_states` in the same file cuts the connection on each save, opens the app on damaged, empty and very large data, and presses each control with no connection. A save that fails and says nothing, a blank page, a page error or data rewritten on opening is filed. A state the app cannot be put into is listed as not checked
- **Screen sizes:** at about 360, 768, 1024, 1440 and 1920 pixels wide, nothing overflows the page or overlaps, and wide content scrolls inside its own box
- **Existing look:** with or without a design note, the current look stays. A fix that visibly changes a screen, a contrast fix included, is dropped with a reason giving the current and proposed values, and listed in the report until the owner asks. An accessibility fix that changes nothing on screen is filed in a story holding only accessibility findings
- **Fake content:** invented metrics, invented testimonials, forms that submit nowhere, empty picture boxes, lorem ipsum and pulsing dots
