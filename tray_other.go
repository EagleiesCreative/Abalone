//go:build !darwin

package main

// No menu-bar / tray icon outside macOS yet (Windows gets notifications only).

func trayInit(a *App)                                     {}
func traySet(dot, title string, color int, l1, l2 string) {}

const hasTray = false
