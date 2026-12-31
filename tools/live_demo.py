"""Practise the live demo on one computer: a real host and workers, with a key to unplug one of them.

Chunks run in plain Python processes instead of containers, so Docker is not needed and nothing is
isolated. It runs only the demo job started from the page. The real demo uses the desktop launcher.
"""
import argparse
from pathlib import Path
import sys
import tempfile
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
from support import Cluster


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--computers', type=int, default=3, choices=range(2, 7))
    args = parser.parse_args()
    names = [f'PC {number}' for number in range(1, args.computers + 1)]
    with tempfile.TemporaryDirectory(prefix='DistributedExec-live-', ignore_cleanup_errors=True) as directory:
        cluster = Cluster(directory)
        try:
            for name in names:
                cluster.add_worker(name, concurrency=2)
            webbrowser.open(f"{cluster.url}/live#ticket={cluster.post('/api/desktop/ticket')['ticket']}")
            print('Choose "Start demo job" in the browser. Then type a number to unplug or reconnect that PC, or q to stop.')
            unplugged = set()
            while (answer := input('> ').strip().lower()) != 'q':
                name = f'PC {answer}'
                if name not in names:
                    print(f'Type a number from 1 to {len(names)}, or q.')
                elif name in unplugged:
                    cluster.add_worker(name, concurrency=2, wait=False)
                    unplugged.remove(name)
                    print(f'{name} is starting again.')
                else:
                    cluster.kill(name)
                    unplugged.add(name)
                    print(f'{name} is unplugged. Within about 10 seconds the others take over its chunks.')
        finally:
            cluster.close()


if __name__ == '__main__':
    main()
