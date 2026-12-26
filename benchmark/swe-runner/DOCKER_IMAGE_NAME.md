# Docker image names in SWE-bench workspaces

The workspace APIs check the image name they receive before starting Docker
or resetting the checkout. A name consisting only of whitespace raises
`ValueError("Docker image name must not be empty")`.

For a nonblank name, any Unicode control character (category `Cc`) raises
`ValueError`, even at the start or end. For example, `"org/image:v1\n"`
fails, while `"  org/image:v1  "` pulls `org/image:v1`.

The check applies to `pull_docker_image()`, `prepare_workspace_from_image()`
and `DockerManager`. The manager checks the name again at `start()` in case
the caller changed it after construction. See [Docker image references](DOCKER_REFS.md)
for the separate registry and mirror rules.
