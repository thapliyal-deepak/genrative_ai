@echo off
curl -4 -X POST http://64.71.158.170:4000/kimodo/generate_bvh ^
  -H "Authorization: Bearer sk-j7n1c8w3cGZIB5cXIzt9WA" ^
  -H "Content-Type: application/json" ^
  -d "{\"prompt\":\"a person performs an elaborate martial arts kata with high kicks, spinning roundhouse, low sweeps, jumping strikes, and finishes with a dramatic backflip landing in a crouched stance\",\"skeleton\":\"g1\",\"duration_sec\":8.0,\"diffusion_steps\":80,\"seed\":101,\"standard_tpose\":true}" ^
  -o martial_arts.bvh
echo Done. Saved to martial_arts.bvh
pause
