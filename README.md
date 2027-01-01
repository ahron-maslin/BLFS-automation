# BLFS-automation:
"A simple Python package that simplifies your BLFS project in many ways..."

## About this project:
This project is designed for people who have built their own LinuxFromScratch (LFS) system, and are now working on the next stage - BeyondLinuxFromScratch (BLFS).
BLFS packages often require many other dependencies to work, and sometimes it is a bit cumbersome to install all of those. ```blfs-pm``` aims to make it easier to install these packages without the stress of downloading everything and calculating, while simultaneously allowing you to still get the full build experience.


## Download and installation:
To get a local copy up and running follow these steps.

### Prerequisites:
<ul>
    <li>A working LFS system (check them out at https://www.linuxfromscratch.org/)</li>
    <li>A working internet connection - you may need to install a couple of BLFS packages like NetworkManager, DHCPClient, and WPA-supplicant.</li>
    <li>A working Python environment</li>
    <li>Python3 package manager (Pip)</li>
    <li>Git (https://www.linuxfromscratch.org/blfs/view/svn/general/git.html)</li>
</ul>

### Installation:

```
pip install blfs-pm
```

## Usage:
It is recommended that the package should always be run as root, in order to prevent errors when installing packages to the system.


This package has many options to list, download, list commands, or install a given package.
Note: once again it is *highly* recommended that you always run this as ```root```!

Usage: ```blfs-pm [-h] [-a] [-b PACKAGE] [-c PACKAGE] [-d PACKAGE] [-f] [-l PACKAGE] [-o] [-r] [-s PACKAGE] [--book-version VERSION] [--systemd] [--refresh-book] [--resume] [--history]```

Note: It is recommended to follow along the installation process in the BLFS book. ```blfs-pm``` is not perfect and I have not tested every BLFS package. There are still some issues with circular dependencies, and at the moment it is best to monitor everything to prevent problems. Additionally, the ```-b (build)``` option will prompt the user to run EVERY command provided for the specific package. Some commands can only be run if optional dependencies are installed (like Texlive, Docbook, etc.). Furthermore, some packages require further kernel configuration (and recompilation) as a prerequisite for installation.

```
  -h, --help                        show this help message and exit

  -a, --all                         Downloads ALL BLFS packages - uses a lot of time and space.

  -b PACKAGE, --build PACKAGE       Install a given Package on the system.

  -c PACKAGE, --commands PACKAGE    List installation (without installing) commands for a given package.
  
  -d PACKAGE, --download PACKAGE    Downloads a given BLFS package along with all of its dependencies.

  -f, --force                       Build the given package even if it is already installed. Installed dependencies are not rebuilt.

  -l PACKAGE, --list PACKAGE        Lists all of the dependencies for a given BLFS package in order of installation.

  -o, --optional                    List, download or build optional dependencies too.

  -r, --recommended                 List, download or build recommended dependencies too.

  -s PACKAGE, --search PACKAGE      Search for a given package.
  --book-version VERSION            BLFS edition to use, e.g. 12.4, 12.4-systemd or svn.
  --systemd                         Use the systemd edition of the book.
  --refresh-book                    Download the package database of this edition again.
  --resume                          Resume the last interrupted build queue.
  --history                         Show recent build history and exit.
  ```

## Additional options:

### Choosing a BLFS edition

Package versions, dependencies and build commands differ between editions of
the book, so `blfs-pm` keeps a separate database for each one. It picks the
edition in this order:

1. `--book-version`, e.g. `blfs-pm --book-version 12.4 -l Cups-2.4.12`.
2. The release recorded in `/etc/lfs-release`, which the LFS book has you
   create. `12.4-systemd` there selects the BLFS 12.4 systemd edition.
3. BLFS 11.3.

`--systemd` selects the systemd edition of whichever release was chosen. From
13.0 on, BLFS is only released for systemd, so those releases always use it.
`svn` is the development book.

An edition that does not ship with `blfs-pm` is downloaded from
linuxfromscratch.org the first time you use it, which takes a few minutes. The
development book changes daily: `blfs-pm --book-version svn --refresh-book`
fetches the current one. Releases from 10.0 on are supported.

An interrupted build can only be resumed with the edition it was started with.

Installed packages are recorded with their version. After switching editions, a
dependency counts as installed only if the version matches the new book;
otherwise the newer version is built.

### State and cache locations

`blfs-pm` keeps the package database, install log, build journal and
downloaded sources outside of its own installed package directory:

- Running as root (the recommended way): `/var/lib/blfs-pm` and
  `/var/cache/blfs-pm/sources`.
- Running as a normal user: `~/.local/state/blfs-pm` and
  `~/.cache/blfs-pm/sources` (respecting `$XDG_STATE_HOME`/`$XDG_CACHE_HOME`).
- `BLFS_PM_STATE_DIR` / `BLFS_PM_CACHE_DIR` override either location
  explicitly.

State from a pre-1.1 install (found alongside the installed package) is
migrated automatically the first time you run a 1.1+ version.

### Resuming an interrupted build

A build queue can be dozens of packages deep and take hours. If it is
interrupted -- Ctrl+C, a failed command, a crash -- `blfs-pm --resume` picks
up at the package that was in progress or failed, skipping everything already
completed. A build stops at the first package that fails, because later ones may
depend on it. `blfs-pm --history` shows recent build attempts and their outcome.


## Contributers: 
Ahron Maslin (creator, maintainer, and designer), Josh W. (moral support), Dan the Man (Chief Psychologist)

## Todo
- [ ] add ```--info``` flag to display information about a package
- [ ] query to install a package if only one search result was found



