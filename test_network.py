import unittest, ctypes as ct
from unittest.mock import patch, Mock
import network as net
from pathlib import Path

class NetworkTest(unittest.TestCase):
    @patch.object(net,'WINDOWS',True)
    def test_server(self):
        with patch.object(net,'shares',return_value=['Фото','Архив']) as fetch:
            v=net.network_view(r'\\192.168.31.44')
            fetch.assert_called_once_with(r'\\192.168.31.44')
            self.assertFalse(v['selectable'])
            self.assertEqual(v['entries'][0],['Фото',True])
            self.assertEqual(net.normalize('smb://192.168.31.44/Фото/А Б'),r'\\192.168.31.44\Фото\А Б')
            self.assertRaises(ValueError,net.normalize,r'\\192.168.31.44')
            self.assertIsNone(net.network_view(r'\\192.168.31.44\Фото'))
            self.assertIsNone(net.network_view(r'D:\Фото'))
    def test_enum(self):
        rows=(net.Share*4)(net.Share('IPC$',3,None),net.Share('Print',1,None),net.Share('Фото',0,None),net.Share('C$',0x80000000,None))
        def enum(host,level,ptr,maximum,count,total,resume):
            ptr._obj.value=ct.addressof(rows)
            count._obj.value=4
            return 0
        lib=Mock()
        lib.NetShareEnum.side_effect=enum
        self.assertEqual(net.shares(r'\\server',lib),['Фото'])
        lib.NetApiBufferFree.assert_called_once()
    @patch.object(net,'WINDOWS',False)
    def test_disconnected(self):
        with patch.object(net,'mounts',return_value={'/mnt/remote':['cifs','//server/archive','/']}):
            guard=net.mount_guard(Path('/mnt/remote/backups'))
            self.assertEqual(net.network_view('@network')['entries'][0][2],'/mnt/remote')
        with patch.object(net,'mounts',return_value={}):
            self.assertRaises(OSError,net.verify_mounts,[guard])
if __name__=='__main__':unittest.main()
