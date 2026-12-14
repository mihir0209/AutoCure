"""Compatibility entry point for deployments that still load main_new:app."""

if __package__:
    from . import main as server
else:
    import main as server

app = server.app
main = server.main


def __getattr__(name):
    return getattr(server, name)


if __name__ == '__main__':
    main()
