"""Failure types and the exit codes the command line reports them with."""

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_BUILD = 3
EXIT_TOO_LARGE = 4
EXIT_AUTH = 5
EXIT_REJECTED = 6
EXIT_BUSY = 7
EXIT_SERVER = 8
EXIT_NETWORK = 9


class DeployError(Exception):
    """A failure with a message fit for the user and an exit code."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
