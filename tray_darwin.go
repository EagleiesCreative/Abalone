//go:build darwin

package main

/*
#cgo CFLAGS: -fobjc-arc
#cgo LDFLAGS: -framework Cocoa
#include <stdlib.h>

void abTrayInitC(void);
void abTraySetC(const char *dot, const char *title, int color, const char *l1, const char *l2);
*/
import "C"

import (
	"unsafe"

	"github.com/wailsapp/wails/v2/pkg/runtime"
)

var trayApp *App

//export goTrayShow
func goTrayShow() {
	if trayApp != nil && trayApp.ctx != nil {
		runtime.WindowShow(trayApp.ctx)
		runtime.WindowUnminimise(trayApp.ctx)
	}
}

//export goTrayQuit
func goTrayQuit() {
	if trayApp != nil && trayApp.ctx != nil {
		runtime.Quit(trayApp.ctx)
	}
}

func trayInit(a *App) {
	trayApp = a
	C.abTrayInitC()
}

// traySet updates the menu-bar item. color: 0 grey, 1 green, 2 amber, 3 red.
func traySet(dot, title string, color int, line1, line2 string) {
	cs := []*C.char{C.CString(dot), C.CString(title), C.CString(line1), C.CString(line2)}
	defer func() {
		for _, c := range cs {
			C.free(unsafe.Pointer(c))
		}
	}()
	C.abTraySetC(cs[0], cs[1], C.int(color), cs[2], cs[3])
}

const hasTray = true
