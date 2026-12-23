const fs = require('node:fs');
const path = require('node:path');
const dotenv = require('dotenv');
const axios = require('axios');

const root = path.resolve(__dirname, '..');
const fields = [
  'root_circumference_mm', 'mid_circumference_mm', 'tip_circumference_mm',
  'inter_phalanx_distance_mm', 'proximal_phalanx_length_mm', 'distal_phalanx_length_mm',
  'joint_to_root_band_middle_mm', 'joint_to_tip_band_middle_mm',
  'wall_thickness_augmentation_mm', 'proximal_band_width_augmentation_mm',
  'distal_band_width_augmentation_mm',
  'proximal_inter_phalanx_distance_mm', 'distal_inter_phalanx_distance_mm',
  'flexion_degrees', 'contracture_flexion_start', 'contracture_flexion_end',
  'contracture_flexion_count', 'include_slit',
];

function readEnv(filename) {
  const location = path.join(root, filename);
  return fs.existsSync(location) ? dotenv.parse(fs.readFileSync(location)) : {};
}

async function main() {
  const [family, ...ids] = process.argv.slice(2);
  if (!['InfinityExtend', 'InfinityFlex'].includes(family) || !ids.length ||
      ids.some(id => !/^[A-Za-z0-9]{4}$/.test(id))) {
    throw new Error('Usage: node scripts/fetch-finger-fixtures.cjs <InfinityExtend|InfinityFlex> <object-id> [...]');
  }

  const target = readEnv('.env.target.production');
  const url = new URL(target.SF_API_URL || 'https://splintfactory.com');
  if (!['https://splintfactory.com', 'https://www.splintfactory.com'].includes(url.origin)) {
    throw new Error('Unexpected production endpoint');
  }
  const key = process.env.SF_API_KEY_PROD || readEnv('.env').SF_API_KEY_PROD || target.SF_API_KEY_PROD;
  if (!key) throw new Error('Production API key not configured');
  const http = axios.create({ baseURL: url.origin, timeout: 15000, maxRedirects: 0,
    headers: { Authorization: `Bearer ${key}` }, validateStatus: () => true });
  const destination = path.join(root, 'test-fixtures');

  for (const objectId of new Set(ids.map(id => id.toUpperCase()))) {
    try {
      const response = await http.get(`/api/design-processing/job-by-id/${objectId}`);
      if (response.status !== 200) throw new Error(`HTTP ${response.status}`);
      const job = response.data;
      if (job.objectId !== objectId || ![family, `${family}2`].includes(job.algorithmName)) {
        throw new Error('unexpected object ID or algorithm');
      }
      const params = typeof job.inputParameters === 'string' ? JSON.parse(job.inputParameters) : job.inputParameters;
      const inputs = Object.fromEntries(fields.filter(field => Object.hasOwn(params, field))
        .map(field => [field, params[field]]));
      const fixture = { algorithm: job.algorithmName, params: JSON.stringify(inputs), metadata: { objectId } };
      const file = path.join(destination, `${family}_${objectId}.fixture.json`);
      fs.writeFileSync(file, JSON.stringify(fixture, null, 2) + '\n', { flag: 'wx', mode: 0o600 });
      console.log(`${objectId}: saved ${job.algorithmName} fixture`);
    } catch (error) {
      const reason = error.code === 'EEXIST' ? 'fixture already exists (not overwritten)' :
        error instanceof SyntaxError || error instanceof TypeError ? 'invalid job response' :
        error.code || error.message;
      console.error(`${objectId}: ${reason}`);
      process.exitCode = 1;
    }
  }
}

main().catch(error => {
  console.error(error.code || error.message);
  process.exitCode = 1;
});