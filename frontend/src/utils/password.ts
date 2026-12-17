/** 统计密码命中的字符类型数：大写字母 / 小写字母 / 数字 / 特殊符号。 */
export function passwordCharacterTypeCount(password: string): number {
  let count = 0
  if (/[A-Z]/.test(password)) count += 1
  if (/[a-z]/.test(password)) count += 1
  if (/[0-9]/.test(password)) count += 1
  // 除 ASCII 字母和数字外的字符（标点、符号、空格等）都按特殊符号统计
  if (/[^A-Za-z0-9]/.test(password)) count += 1
  return count
}

/** 校验密码长度和字符类型，返回错误提示；通过时返回空字符串。 */
export function validatePasswordPolicy(password: string, minLength: number): string {
  if (password.length < minLength) {
    return `密码长度不能少于 ${minLength} 位`
  }
  if (passwordCharacterTypeCount(password) < 2) {
    return '密码至少需要包含大写字母、小写字母、数字、特殊符号中的 2 种类型'
  }
  return ''
}
