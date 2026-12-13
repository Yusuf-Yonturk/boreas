%global buildforkernels akmod
%global debug_package %{nil}

Name:           boreas-smu-kmod
Version:        1
Release:        2%{?dist}
Summary:        Kernel module for boreas-smu
License:        GPL-2.0-only
Source0:        boreas-smu-%{version}.tar.gz
ExclusiveArch:  x86_64

BuildRequires:  kmodtool
%{expand:%(kmodtool --target %{_target_cpu} --repo rpmfusion --kmodname %{name} %{?buildforkernels:--%{buildforkernels}} %{?kernels:--for-kernels "%{?kernels}"} 2>/dev/null) }

%description
Kernel module (boreas_smu) built via akmods.

%if "%{?buildforkernels}" == "akmod"
%package common
Summary:        Common files for boreas-smu kernel module
Provides:       %{name}-common = %{version}-%{release}
Requires:       boreas-smu-kmod >= %{version}

%description common
Common configuration and metadata files for the boreas-smu kernel module.
%endif

%prep
%{?kmodtool_check}
kmodtool --target %{_target_cpu} --repo rpmfusion --kmodname %{name} %{?buildforkernels:--%{buildforkernels}} %{?kernels:--for-kernels "%{?kernels}"} 2>/dev/null
%setup -q -c -T -a 0

for kernel_version in %{?kernel_versions}; do
    cp -a smu _kmod_build_${kernel_version%%___*}
done

%build
for kernel_version in %{?kernel_versions}; do
    make %{?_smp_mflags} -C _kmod_build_${kernel_version%%___*} KDIR="${kernel_version##*___}" all
done

%install
for kernel_version in %{?kernel_versions}; do
    install -D -m 755 _kmod_build_${kernel_version%%___*}/boreas_smu.ko \
        %{buildroot}%{kmodinstdir_prefix}/${kernel_version%%___*}/%{kmodinstdir_postfix}/boreas_smu.ko
    chmod a+x %{buildroot}%{kmodinstdir_prefix}/${kernel_version%%___*}/%{kmodinstdir_postfix}/boreas_smu.ko
done

%if "%{?buildforkernels}" == "akmod"
mkdir -p %{buildroot}%{_modulesloaddir}
echo "boreas_smu" > %{buildroot}%{_modulesloaddir}/boreas_smu.conf
%endif

%{?akmod_install}

%if "%{?buildforkernels}" == "akmod"
%files common
%{_modulesloaddir}/boreas_smu.conf
%endif

%changelog
* Sun Dec 13 2026 Yusuf Yontürk - 1-2
- The module gains the CPU tuning operations (limits, Curve Optimizer); rebuild it

* Tue Dec 01 2026 DarshK35 <darsh.kumar2002@gmail.com> - 1-1
- Initial package
