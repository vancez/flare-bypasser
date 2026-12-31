#!/bin/bash

# Check Root User

# If you want to run as another user, please modify $EUID to be owned by this user
if [[ "$EUID" -ne '0' ]]; then
    echo "$(tput setaf 1)Error: You must run this script as root!$(tput sgr0)"
    exit 1
fi

# Set the desired GitHub repository
repo="go-gost/gost"
base_url="https://api.github.com/repos/$repo/releases"

# Function to download and install gost
install_gost() {
    version=$1
    # Detect the operating system
    if [[ "$(uname)" == "Linux" ]]; then
        os="linux"
    elif [[ "$(uname)" == "Darwin" ]]; then
        os="darwin"
    elif [[ "$(uname)" == "MINGW"* ]]; then
        os="windows"
    else
        echo "Unsupported operating system."
        exit 1
    fi

    # Detect the CPU architecture
    arch=$(uname -m)
    case $arch in
    x86_64)
        cpu_arch="amd64"
        ;;
    armv5*)
        cpu_arch="armv5"
        ;;
    armv6*)
        cpu_arch="armv6"
        ;;
    armv7*)
        cpu_arch="armv7"
        ;;
    aarch64)
        cpu_arch="arm64"
        ;;
    i686)
        cpu_arch="386"
        ;;
    mips64*)
        cpu_arch="mips64"
        ;;
    mips*)
        cpu_arch="mips"
        ;;
    mipsel*)
        cpu_arch="mipsle"
        ;;
    *)
        echo "Unsupported CPU architecture." >&2
        exit 1
        ;;
    esac
    if [[ "$version" == "latest" ]]; then
        get_download_url="$base_url/latest"
    else
        get_download_url="$base_url/tags/$version"
    fi
    download_url=$(curl -fsSL "$get_download_url" | grep -Eo "\"browser_download_url\": \"[^\"]*_${os}_${cpu_arch}\.tar\.gz\"" | awk -F'["]' '{print $4}' | head -n1)

    if [[ -z "$download_url" ]]; then
        echo "Can't find gost tar.gz download url for ${os}_${cpu_arch} (version: $version)" >&2
        exit 1
    fi

    # Download the binary
    echo "Downloading gost version $version... (by $download_url)"
    curl -fsSL -o gost.tar.gz "$download_url" || { echo "gost download by $download_url failed" >&2 ; exit 1 ; }

    # Extract and install the binary
    echo "Installing gost..."
    tar -xzf gost.tar.gz || { echo "gost unarchive failed by $download_url" >&2 ; exit 1 ; }
    chmod +x gost || { echo "gost binary not found after unarchive" >&2 ; exit 1 ; }
    mv gost /usr/local/bin/gost || { echo "gost not found after install" >&2 ; exit 1 ; }

    echo "gost installation completed!"
}

# Check if --install option provided
if [[ "$1" == "--install" ]]; then
    # Install the latest stable version automatically
    install_gost "latest"
else
    # Retrieve available versions from GitHub API
    curl -fsSL "$base_url" >/tmp/gost-versions.out 2>/tmp/gost-versions.err || {
      echo "can't get available gost versions:" >&2 ;
      cat /tmp/gost-versions.err >&2 ;
      exit 1 ;
    }

    versions=$(grep -oP 'tag_name": "\K[^"]+' /tmp/gost-versions.out)

    if [[ "$versions" == "" ]]; then
      echo "Can't get versions by url: $base_url" >&2
      exit 1
    fi

    # Display available versions to the user
    echo "Available gost versions:"
    select version in $versions; do
        if [[ -n $version ]]; then
            install_gost $version
            break
        else
            echo "Invalid choice! Please select a valid option."
        fi
    done
fi
