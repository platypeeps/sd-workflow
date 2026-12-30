fix(plugins): keep Jira alerts and seen states while Jira is off

With Jira off, a GitHub sync read no Jira assignment and called the
Jira mentions read. It acknowledged each open Jira alert and dropped
the assignments it had seen, so turning Jira on filed them as new.

The run now leaves both as they stand. An assignment no read saw files
nothing until Jira is on.

Closes: sd:16365
