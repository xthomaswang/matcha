#!/bin/sh
set -eu
cd "$(dirname "$0")"
mkdir -p build
xcrun swiftc -O -swift-version 5 -framework AppKit -o build/MatchaMenu MatchaMenu.swift
