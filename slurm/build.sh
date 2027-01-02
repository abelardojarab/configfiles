#!/bin/bash
# Builds Slurm 19.05.5, the controller's version, on a node whose Ubuntu only
# packages a newer one. Expects the source in ~/src/slurm-19.05.5/src. Newer GCC
# needs the older C rules. Only src is built: the HTML docs need a "python"
# command. To install, in the build directory:
#   sudo make -C src install && sudo ldconfig
# The build reads /etc/slurm, and Puppet writes slurm.conf to /etc/slurm-llnl:
# make one a link to the other, or link slurm.conf and cgroup.conf. Then copy
# slurmd.service to /etc/systemd/system and enable it.
set -e
mkdir -p ~/src/slurm-19.05.5/build
cd ~/src/slurm-19.05.5/build
c_flags=(-O2 -g "-std=gnu11" -fcommon -Wno-error
  -Wno-implicit-function-declaration -Wno-int-conversion
  -Wno-incompatible-pointer-types)
../src/configure --prefix=/usr/local --sysconfdir=/etc/slurm --with-munge \
  --disable-gtktest --without-hdf5 LDFLAGS="-z muldefs" CFLAGS="${c_flags[*]}" \
  > configure.out 2>&1
nice -n 15 make -C src -j"${J:-6}" > make.out 2>&1
