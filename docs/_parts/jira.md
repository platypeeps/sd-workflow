---
title: Jira
builtin: jira
order: 110
about: >-
  With Jira off, no sync asks Jira, no list shows a Jira ticket, and a task has no File Jira issue.
when_off: >-
  With Jira off, Tickets, Tracked and Today show no Jira ticket, `sd status` has no Jira section, a task has no File Jira issue, and `sd db repo jira-project` answers `Jira is off on this machine, so nothing was written`.
check: >-
  for Jira, `sd shadow sync` names `jira`
---
Jira has no page: it is the Jira tickets on Tickets, Tracked and Today, their sync, File Jira issue on Tasks and a repository's Jira project on Repos; off, none of them is drawn, nothing asks Jira, and the stored tickets and open Jira alerts stay.
