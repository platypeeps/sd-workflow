fix(build): a moved retry catches its checkout up to origin

Review of build/sd-1688: a Retry routed to a host other than the one
that holds the bundle's work resumed that host's kept worktree, or
its local branch, as it was. Neither had the other host's later push,
so the builder worked without it and enqueue refused the head.

When work_elsewhere names another host, the worktree step fetches and
fast-forwards the checkout to origin/<branch>. It blocks when origin
lacks the branch or the two heads diverged, naming both.

Closes: sd:10143
