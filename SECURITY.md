# Security

postgres-simulator is a test tool. It keeps everything in the memory of the process that runs it and sends nothing anywhere.
Parameters are written into the statement text before it is parsed, as some real drivers do on the client. Do not use it as a database for real data.

The fixtures in `tests/fixtures` hold invented data and no credentials.

To report a problem, open an issue at https://github.com/phungmanhcuong/postgres-simulator/issues. For something that should
not be public, use GitHub's private vulnerability reporting on the repository.
