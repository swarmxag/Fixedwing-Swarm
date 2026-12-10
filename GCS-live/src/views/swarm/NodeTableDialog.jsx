import PropTypes from 'prop-types';
import React, { useEffect, useState } from 'react';
import { useDispatch } from 'react-redux';
import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControlLabel,
  Radio,
  RadioGroup,
  TextField,
  Typography,
} from '@material-ui/core';

import messageHub from '~/message-hub';
import { showError } from '~/features/snackbar/actions';
import { showNotification } from '~/features/snackbar/slice';
import { MessageSemantics } from '~/features/snackbar/types';

const explainRefusal = (out) => {
  if (!out || typeof out !== 'object') {
    // A server without this feature answers with an empty message.
    return 'Not saved: the server does not support this. Restart the server so it runs the current version.';
  }
  const reason = out.reason || 'unknown';
  if (reason === 'invalid') {
    return `Not saved: ${out.detail}`;
  }
  if (reason === 'single_computer_swarm_running') {
    return 'Not saved: the single-laptop swarm program is still running on this laptop. Close the medur_fixed_wing window first.';
  }
  if (reason.startsWith('onboard_master_running:')) {
    return `Not saved: the onboard computer of UAV ${reason.split(':')[1]} is still master. Close its swarm program first.`;
  }
  return `Not saved: ${reason}`;
};

/** Next row: UAV number + 1, last IP's final number + 1 (192.168.6.101 -> .102). */
const nextRow = (rows) => {
  const last = rows[rows.length - 1];
  if (!last) {
    return { id: '1', ip: '' };
  }
  const id = String((Number.parseInt(last.id, 10) || rows.length) + 1);
  const parts = String(last.ip).trim().split('.');
  const end = Number.parseInt(parts[3], 10);
  const ip =
    parts.length === 4 && end >= 0 && end < 254
      ? [...parts.slice(0, 3), end + 1].join('.')
      : '';
  return { id, ip };
};

/**
 * Edits the swarm node table (single laptop / onboard computers and their
 * IPs). The server saves it and applies it at once, no restart. Choosing the
 * master stays a separate operator action.
 */
const NodeTableDialog = ({ open, config, onClose, onSaved }) => {
  const dispatch = useDispatch();
  const [mode, setMode] = useState('single');
  const [rows, setRows] = useState([]);
  const [busy, setBusy] = useState(false);

  // Start from what the server has whenever the dialog opens.
  useEffect(() => {
    if (open) {
      setMode(config?.mode === 'onboard' ? 'onboard' : 'single');
      setRows(
        (config?.nodes || []).map((n) => ({ id: String(n.id), ip: n.ip }))
      );
    }
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  const setRow = (index, key, value) =>
    setRows((current) =>
      current.map((row, i) => (i === index ? { ...row, [key]: value } : row))
    );

  const save = async () => {
    setBusy(true);
    try {
      const res = await messageHub.sendMessage({
        type: 'X-UAV-socket',
        message: 'swarm_nodes',
        ids: [],
        mode,
        nodes: rows.filter((r) => r.id.trim() || r.ip.trim()),
      });
      const out = res?.body?.message;
      if (out?.ok) {
        dispatch(
          showNotification({
            message:
              mode === 'single'
                ? 'Swarm set to single-laptop mode'
                : 'Swarm node table saved. Press Set Origin, then choose the master.',
            semantics: MessageSemantics.SUCCESS,
          })
        );
        onSaved();
        onClose();
      } else {
        dispatch(showError(explainRefusal(out)));
      }
    } catch (e) {
      dispatch(showError(`Node table not saved: ${e?.message}`));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onClose={onClose} maxWidth='xs' fullWidth>
      <DialogTitle>Swarm computers</DialogTitle>
      <DialogContent>
        <RadioGroup value={mode} onChange={(e) => setMode(e.target.value)}>
          <FormControlLabel
            value='single'
            control={<Radio color='primary' />}
            label='Single laptop (swarm runs on this laptop)'
          />
          <FormControlLabel
            value='onboard'
            control={<Radio color='primary' />}
            label='Onboard computers (one per UAV)'
          />
        </RadioGroup>

        <Box mt={1} style={{ opacity: mode === 'onboard' ? 1 : 0.5 }}>
          <Typography variant='caption' component='div'>
            {mode === 'onboard'
              ? 'UAV number and the IP of its onboard computer.'
              : 'Kept for when you switch back to onboard computers.'}
          </Typography>
          {rows.map((row, i) => (
            <Box key={i} display='flex' alignItems='center' style={{ gap: 8 }}>
              <TextField
                label='UAV'
                value={row.id}
                style={{ width: 60 }}
                onChange={(e) => setRow(i, 'id', e.target.value)}
              />
              <TextField
                label='Onboard computer IP'
                value={row.ip}
                style={{ flex: 1 }}
                onChange={(e) => setRow(i, 'ip', e.target.value)}
              />
              <Button
                size='small'
                onClick={() => setRows(rows.filter((_, j) => j !== i))}
              >
                Remove
              </Button>
            </Box>
          ))}
          <Button
            size='small'
            style={{ marginTop: 8 }}
            onClick={() => setRows([...rows, nextRow(rows)])}
          >
            + Add UAV
          </Button>
        </Box>

        {config?.file && (
          <Typography variant='caption' component='div' style={{ marginTop: 12 }}>
            Saved to {config.file}
          </Typography>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          color='primary'
          variant='contained'
          disabled={busy}
          onClick={save}
        >
          Save
        </Button>
      </DialogActions>
    </Dialog>
  );
};

NodeTableDialog.propTypes = {
  open: PropTypes.bool,
  config: PropTypes.object,
  onClose: PropTypes.func,
  onSaved: PropTypes.func,
};

export default NodeTableDialog;
