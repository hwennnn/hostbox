//go:build !linux

package main

import (
	"errors"
	"io"
	"net"
)

func becomeInit() {}

func listenVsock(bool) (func() (io.ReadWriteCloser, error), error) {
	return nil, errors.ErrUnsupported
}

func dialAs(network, address string, _ uint32) (net.Conn, error) { return net.Dial(network, address) }

type guestRandom struct{}

func (guestRandom) addEntropy([]byte) error { return errors.ErrUnsupported }
func (guestRandom) reseed() error           { return errors.ErrUnsupported }
