"""Publish a private offline snapshot without replacing an existing path."""
import os


def publish(source, destination):
    # Flush content before making its final name visible. A failure before link
    # leaves no destination; a directory-sync failure leaves a valid snapshot
    # whose power-loss durability is unknown, so callers must report failure.
    with open(source, 'rb') as stream:
        os.fsync(stream.fileno())
    os.link(source, destination)
    directory = os.open(os.path.dirname(os.path.abspath(destination)), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
